"""Report usage from the firewall proxy's token log."""

import json
import os
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from common import REVIEWERS, progress


PHASES = {
    f"{reviewer}-{stage}{suffix}": (model, stage.capitalize() + label)
    for stage in ("review", "exchange", "rebuttal")
    for reviewer, (model, _) in REVIEWERS.items()
    for suffix, label in (("", ""), ("-retry", " retry"))
}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def proxy_logs_dir(phase: str) -> Path:
    return Path(os.environ["RUNNER_TEMP"]) / "pr-review-usage" / phase


def record_elapsed(phase: str, elapsed: float) -> None:
    if "RUNNER_TEMP" in os.environ:
        directory = proxy_logs_dir(phase)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "elapsed.txt").write_text(f"{elapsed:.3f}\n", encoding="utf-8")


def read_usage(path: Path, label: str) -> tuple[Counter[str], Decimal | None, bool]:
    tokens: Counter[str] = Counter()
    credits = Decimal(0)
    credits_complete = tokens_complete = True
    seen = set()
    with path.open(encoding="utf-8") as log:
        for line_no, line in enumerate(log, 1):
            try:
                record = json.loads(line, parse_float=Decimal)
            except json.JSONDecodeError:
                progress(f"{label}: invalid token usage JSON on line {line_no}")
                credits_complete = tokens_complete = False
                continue
            if not isinstance(record, dict) or record.get("event") != "token_usage":
                continue
            request = record.get("request_id")
            if not isinstance(request, str) or not request:
                progress(f"{label}: invalid request ID on token usage line {line_no}")
                credits_complete = tokens_complete = False
                continue
            if request in seen:
                continue
            seen.add(request)
            counts = {
                key: record[key] for key in TOKEN_FIELDS if type(record.get(key)) is int and record[key] >= 0
            }
            tokens.update(counts)
            tokens_complete = tokens_complete and len(counts) == len(TOKEN_FIELDS)
            credit = record.get("ai_credits_this_response")
            if type(credit) is int:
                credit = Decimal(credit)
            if isinstance(credit, Decimal) and credit.is_finite() and credit >= 0:
                credits += credit
                estimate = f", {credit:,.6f} estimated AI credits"
            else:
                credits_complete = False
                estimate = ""
            duration = record.get("duration_ms")
            timing = f" in {duration / 1000:.1f}s" if type(duration) is int and 0 <= duration <= 3_600_000 else ""
            usage = ", ".join(
                f"{counts[key]:,} {name}" if key in counts else f"{name} unavailable"
                for key, name in zip(TOKEN_FIELDS, ("input", "output", "cache read", "cache write"))
            )
            progress(f"{label} request #{len(seen)}{timing}: {usage}{estimate}")
    return tokens, credits if seen and credits_complete else None, bool(seen) and credits_complete and tokens_complete


def usage_row(
    model: str, label: str, tokens: Counter[str], credits: Decimal | None, elapsed: Decimal | None,
) -> str:
    columns = [f"{tokens[key]:,}" if key in tokens else "Unavailable" for key in TOKEN_FIELDS]
    columns.append(f"{credits:,.6f}" if credits is not None else "Unavailable")
    columns.append(f"{elapsed:,.1f}s" if elapsed is not None else "Unavailable")
    return "| " + " | ".join([model, label, *columns]) + " |"


def summarize() -> str:
    lines = ["### Copilot token usage", ""]
    rows = []
    total_tokens: Counter[str] = Counter()
    total_credits: Decimal | None = Decimal(0)
    total_elapsed: Decimal | None = Decimal(0)
    complete = True
    for phase, (model, stage) in PHASES.items():
        directory = proxy_logs_dir(phase)
        if not directory.is_dir():
            continue
        try:
            tokens, credits, usage_complete = read_usage(directory / "api-proxy-logs" / "token-usage.jsonl", phase)
        except (OSError, UnicodeError) as error:
            progress(f"{phase}: could not read the firewall token log: {error}")
            tokens, credits, usage_complete = Counter(), None, False
        path = directory / "elapsed.txt"
        elapsed = None
        if path.is_file():
            try:
                value = Decimal(path.read_text(encoding="utf-8").strip())
                if not value.is_finite() or value < 0:
                    raise ValueError("expected non-negative elapsed seconds")
                elapsed = value
            except (OSError, UnicodeError, InvalidOperation, ValueError):
                progress(f"{phase}: could not read elapsed time")
        rows.append(usage_row(model, stage if usage_complete else f"{stage} (partial)", tokens, credits, elapsed))
        total_tokens.update(tokens)
        total_credits = total_credits + credits if total_credits is not None and credits is not None else None
        total_elapsed = total_elapsed + elapsed if total_elapsed is not None and elapsed is not None else None
        complete = complete and usage_complete and elapsed is not None
    if not rows:
        return "\n".join(lines + ["No model passes started.", ""])
    return "\n".join(lines + [
        "| Model | Stage | Input | Output | Cache read | Cache write | AI credits (estimate) | Elapsed |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        *rows, usage_row("All", "Total" if complete else "Partial total", total_tokens, total_credits, total_elapsed), "",
        "Input is reported by the provider and can already include cache tokens. "
        "Partial rows can undercount usage. "
        "Credit estimates come from the firewall, not the GitHub bill.",
        "",
    ])


def main() -> None:
    summary = summarize()
    print(summary, end="")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(summary)


if __name__ == "__main__":
    main()
