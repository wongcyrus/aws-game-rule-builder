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


_DEFAULT_BEDROCK_SERVICES: tuple[str, ...] = (
    "Amazon Bedrock",
    "Amazon Bedrock Service",
    "Amazon Bedrock AgentCore",
)


def discover_bedrock_services(
    ce_client: Any,
    *,
    start_date: str,
    end_date: str,
) -> list[str]:
    """Discover all Bedrock-related AWS Cost Explorer SERVICE values in the billing window."""
    if not hasattr(ce_client, "get_dimension_values"):
        return ["Amazon Bedrock"]
    try:
        discovered: list[str] = []
        next_token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "TimePeriod": {"Start": start_date, "End": end_date},
                "Dimension": "SERVICE",
                "Context": "COST_AND_USAGE",
            }
            if next_token:
                kwargs["NextPageToken"] = next_token
            resp = ce_client.get_dimension_values(**kwargs)
            for item in resp.get("DimensionValues", []):
                val = str(item.get("Value") or "").strip()
                if val and "bedrock" in val.lower() and val not in discovered:
                    discovered.append(val)
            next_token = resp.get("NextPageToken")
            if not next_token:
                break
        if discovered:
            return sorted(discovered)
    except Exception:
        pass
    return list(_DEFAULT_BEDROCK_SERVICES)


def _compute_effective_usd_per_1m(usd: float, qty: float, unit: str) -> float | None:
    if qty <= 0:
        return None
    u = unit.strip().lower()
    if "1k" in u or "1,000" in u or "1000" in u:
        return round(usd / (qty / 1000.0), 6)
    if "1m" in u or "million" in u or "1,000,000" in u or "1000000" in u:
        return round(usd / qty, 6)
    return None


def fetch_bedrock_costs(
    ce_client: Any,
    *,
    start_date: str,
    end_date: str,
    services: list[str] | None = None,
    include_credits: bool = False,
) -> dict[str, Any]:
    """Query ce:GetCostAndUsage for Bedrock UnblendedCost & UsageQuantity across Bedrock services."""
    resolved_services = (
        list(services)
        if services is not None
        else discover_bedrock_services(ce_client, start_date=start_date, end_date=end_date)
    )
    by_usage_type: dict[str, float] = defaultdict(float)
    by_service: dict[str, float] = defaultdict(float)
    qty_by_usage_type: dict[str, float] = defaultdict(float)
    unit_by_usage_type: dict[str, str] = {}
    by_day: dict[str, float] = defaultdict(float)
    next_token: str | None = None

    while True:
        kwargs: dict[str, Any] = {
            "TimePeriod": {"Start": start_date, "End": end_date},
            "Granularity": "DAILY",
            "Metrics": ["UnblendedCost", "UsageQuantity"],
            "Filter": {
                "And": [
                    {
                        "Dimensions": {
                            "Key": "SERVICE",
                            "Values": resolved_services,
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
            "GroupBy": [
                {"Type": "DIMENSION", "Key": "SERVICE"},
                {"Type": "DIMENSION", "Key": "USAGE_TYPE"},
            ],
        }
        if next_token:
            kwargs["NextPageToken"] = next_token

        resp = ce_client.get_cost_and_usage(**kwargs)
        for day_row in resp.get("ResultsByTime", []):
            day_key = str(day_row.get("TimePeriod", {}).get("Start", "unknown"))
            for group in day_row.get("Groups", []):
                keys = group.get("Keys") or ["unknown"]
                if len(keys) >= 2:
                    service_name = str(keys[0])
                    usage_type = str(keys[1])
                else:
                    service_name = resolved_services[0] if resolved_services else "Amazon Bedrock"
                    usage_type = str(keys[0])
                metrics = group.get("Metrics", {})
                amount_str = metrics.get("UnblendedCost", {}).get("Amount", "0")
                amount = float(amount_str)
                qty_metric = metrics.get("UsageQuantity", {})
                qty = float(qty_metric.get("Amount", "0") or "0")
                unit = str(qty_metric.get("Unit", "") or "")
                by_usage_type[usage_type] += amount
                by_service[service_name] += amount
                qty_by_usage_type[usage_type] += qty
                if unit and usage_type not in unit_by_usage_type:
                    unit_by_usage_type[usage_type] = unit
                by_day[day_key] += amount

        next_token = resp.get("NextPageToken")
        if not next_token:
            break

    total_usd = round(sum(by_usage_type.values()), 6)
    sorted_usage = {
        k: round(v, 6)
        for k, v in sorted(by_usage_type.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    sorted_services = {
        k: round(v, 6)
        for k, v in sorted(by_service.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    usage_details: dict[str, dict[str, Any]] = {}
    for usage_type, usd in sorted_usage.items():
        qty = round(qty_by_usage_type.get(usage_type, 0.0), 6)
        unit = unit_by_usage_type.get(usage_type, "")
        eff_per_1m = _compute_effective_usd_per_1m(usd, qty, unit)
        usage_details[usage_type] = {
            "usd": usd,
            "quantity": qty,
            "unit": unit,
            "effective_usd_per_1m": eff_per_1m,
        }
    sorted_days = {k: round(v, 6) for k, v in sorted(by_day.items())}
    summary: dict[str, Any] = {
        "start_date": start_date,
        "end_date_exclusive": end_date,
        "services": resolved_services,
        "total_usd": total_usd,
        "by_service": sorted_services,
        "by_usage_type": sorted_usage,
        "usage_details": usage_details,
        "by_day": sorted_days,
    }
    if include_credits:
        summary["credit_breakdown"] = fetch_bedrock_credit_summary(
            ce_client,
            start_date=start_date,
            end_date=end_date,
            services=resolved_services,
        )
    return summary


def fetch_bedrock_credit_summary(
    ce_client: Any,
    *,
    start_date: str,
    end_date: str,
    services: list[str],
) -> dict[str, Any]:
    """Query ce:GetCostAndUsage grouped by RECORD_TYPE to show pre-credit Usage, Credits, and Net."""
    by_record_type: dict[str, float] = defaultdict(float)
    next_token: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "TimePeriod": {"Start": start_date, "End": end_date},
            "Granularity": "MONTHLY",
            "Metrics": ["UnblendedCost"],
            "Filter": {
                "Dimensions": {
                    "Key": "SERVICE",
                    "Values": services,
                }
            },
            "GroupBy": [{"Type": "DIMENSION", "Key": "RECORD_TYPE"}],
        }
        if next_token:
            kwargs["NextPageToken"] = next_token
        resp = ce_client.get_cost_and_usage(**kwargs)
        for row in resp.get("ResultsByTime", []):
            for group in row.get("Groups", []):
                rtype = str((group.get("Keys") or ["Unknown"])[0])
                amt = float(
                    group.get("Metrics", {})
                    .get("UnblendedCost", {})
                    .get("Amount", "0")
                )
                by_record_type[rtype] += amt
        next_token = resp.get("NextPageToken")
        if not next_token:
            break

    rounded = {k: round(v, 6) for k, v in sorted(by_record_type.items())}
    net_usd = round(sum(rounded.values()), 6)
    return {
        "by_record_type": rounded,
        "usage_usd": rounded.get("Usage", 0.0),
        "credit_usd": rounded.get("Credit", 0.0),
        "refund_usd": rounded.get("Refund", 0.0),
        "net_usd": net_usd,
    }


def format_cost_report(summary: dict[str, Any]) -> str:
    """Format deterministic Bedrock Cost Explorer summary for CLI output."""
    lines = [
        f"Amazon Bedrock Cost Explorer Report ({summary['start_date']} to {summary['end_date_exclusive']} exclusive)",
        f"Total UnblendedCost (excl. Credits/Refunds): ${summary['total_usd']:.6f}",
    ]
    by_service = summary.get("by_service") or {}
    if len(by_service) > 1 or (by_service and list(by_service.keys()) != ["Amazon Bedrock"]):
        lines.append("")
        lines.append("By Service:")
        for svc, usd in by_service.items():
            lines.append(f"  - {svc}: ${usd:.6f}")

    credit_breakdown = summary.get("credit_breakdown")
    if isinstance(credit_breakdown, dict):
        lines.append("")
        lines.append("Pre-Credit Usage vs. Credits / Net Invoice:")
        lines.append(f"  - Pre-Credit Usage: ${credit_breakdown.get('usage_usd', 0.0):.6f}")
        lines.append(f"  - Credits Applied:  ${credit_breakdown.get('credit_usd', 0.0):.6f}")
        if credit_breakdown.get("refund_usd", 0.0):
            lines.append(f"  - Refunds Applied:  ${credit_breakdown.get('refund_usd', 0.0):.6f}")
        lines.append(f"  - Net Invoice USD:  ${credit_breakdown.get('net_usd', 0.0):.6f}")

    lines.extend(["", "By Usage Type:"])
    by_usage = summary.get("by_usage_type") or {}
    usage_details = summary.get("usage_details") or {}
    if not by_usage:
        lines.append("  (no billed Amazon Bedrock usage reported in this window)")
    else:
        for usage_type, usd in by_usage.items():
            detail = usage_details.get(usage_type) or {}
            qty = detail.get("quantity", 0.0)
            unit = detail.get("unit", "")
            eff = detail.get("effective_usd_per_1m")
            if eff is not None and qty > 0:
                lines.append(
                    f"  - {usage_type}: ${usd:.6f} ({qty:g} {unit}; eff ${eff:.4f}/1M)"
                )
            elif qty > 0 and unit:
                lines.append(f"  - {usage_type}: ${usd:.6f} ({qty:g} {unit})")
            else:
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
    parser.add_argument(
        "--include-credits",
        action="store_true",
        help="Also query RECORD_TYPE breakdown showing Pre-Credit Usage, Credits Applied, and Net Invoice.",
    )
    args = parser.parse_args(argv)

    start_str, end_str = resolve_date_range(args.days, args.start, args.end)
    session = STRANDS_CONFIG.create_boto_session()
    ce_client = session.client("ce", region_name="us-east-1")
    summary = fetch_bedrock_costs(
        ce_client,
        start_date=start_str,
        end_date=end_str,
        include_credits=args.include_credits,
    )
    print(format_cost_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
