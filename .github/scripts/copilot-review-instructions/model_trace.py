import json
import logging
import math
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from copilot_model import EVIDENCE_JSON_PREFIX, json_response_text
from public_data import safe_payload


AI_CREDITS = "Reported AI credits"
METRICS = {
    AI_CREDITS: "github.copilot.nano_aiu",
    "Input tokens": "gen_ai.usage.input_tokens",
    "Output tokens": "gen_ai.usage.output_tokens",
    "Cache-read tokens": "gen_ai.usage.cache_read.input_tokens",
    "Cache-write tokens": "gen_ai.usage.cache_write.input_tokens",
}
MESSAGE_ATTRIBUTES = ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions")


def model_label(model):
    return model if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}", model or "") else "unknown"


def metric_value(attributes, metric, key):
    value = attributes.get(key)
    if type(value) is int and value >= 0:
        return value
    if metric == AI_CREDITS and type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def safe_trace_messages(attributes, credentials):
    # The SDK stores message objects as JSON strings, and response text may itself be JSON.
    pending = [attributes.get(key) for key in MESSAGE_ATTRIBUTES]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            if not safe_payload(value) or any(token in value for token in credentials):
                return False
            text = json_response_text(value.strip()).removeprefix(EVIDENCE_JSON_PREFIX).lstrip()
            if text.startswith(("{", "[", '"')):
                try:
                    pending.append(json.loads(text))
                except json.JSONDecodeError:
                    continue
    return True


@dataclass
class ModelCall:
    stage: str
    model: str
    completed: bool = False
    wall_seconds: float = 0


@dataclass
class Totals:
    started: int = 0
    traced: int = 0
    wall_seconds: float = 0
    sums: dict[str, int | float] = field(default_factory=dict)
    missing: set[str] = field(default_factory=set)

    def add(self, attributes, call: ModelCall):
        self.started += 1
        self.traced += attributes is not None
        self.wall_seconds += call.wall_seconds
        for metric, key in METRICS.items():
            value = metric_value(attributes or {}, metric, key)
            if value is None or not call.completed:
                self.missing.add(metric)
            if value is not None:
                self.sums[metric] = self.sums.get(metric, 0) + value

    def cells(self):
        yield f"{self.traced}/{self.started}"
        for metric in METRICS:
            value = self.sums.get(metric)
            if value is None:
                yield "unavailable"
                continue
            text = f"{value / 1_000_000_000:.9f}".rstrip("0").rstrip(".") if metric == AI_CREDITS else str(value)
            yield text + (" (partial)" if metric in self.missing else "")
        yield f"{self.wall_seconds:.1f}"


class ModelTrace:
    def __init__(self, source, destination):
        self.source = source
        self.destination = destination
        self.started = monotonic()
        self.calls: dict[str, ModelCall] = {}

    @classmethod
    @contextmanager
    def temporary(cls, destination):
        with TemporaryDirectory(prefix="copilot-trace-") as directory:
            yield cls(Path(directory) / "copilot-trace.jsonl", destination)

    @contextmanager
    def request(self, stage, configured_model):
        session_id = str(uuid4())
        call = self.calls[session_id] = ModelCall(stage, model_label(configured_model))
        label = f"call={len(self.calls)} stage={stage} model={call.model} session={session_id}"
        started = monotonic()
        print(f"Copilot trace: {label} started", file=sys.stderr, flush=True)
        try:
            yield session_id
            call.completed = True
        finally:
            call.wall_seconds = monotonic() - started
            outcome = "completed" if call.completed else "interrupted"
            print(f"Copilot trace: {label} {outcome} after {call.wall_seconds:.1f} s",
                  file=sys.stderr, flush=True)

    def export(self):
        roots = {}
        ambiguous = set()
        credentials = [value for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
                       if (value := os.environ.get(name))]
        try:
            self.destination.unlink(missing_ok=True)
            if not self.source.is_file():
                if self.calls:
                    logging.warning("No Copilot trace was exported")
                return roots
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            with (self.source.open(encoding="utf-8") as source,
                  self.destination.open("w", encoding="utf-8", newline="\n") as destination):
                for number, line in enumerate(source, 1):
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        logging.warning("Skipping malformed Copilot trace record %d", number)
                        continue
                    attributes = record.get("attributes") if isinstance(record, dict) else None
                    try:
                        safe = (safe_payload(record) and not any(token in line for token in credentials)
                                and (attributes is None or (isinstance(attributes, dict)
                                     and safe_trace_messages(attributes, credentials))))
                    except (UnicodeError, RecursionError):
                        safe = False
                    if not safe:
                        logging.warning("Withholding Copilot trace record %d that failed the public-data check", number)
                        continue
                    destination.write(line)
                    if not line.endswith("\n"):
                        destination.write("\n")
                    if (not isinstance(attributes, dict) or record.get("parentSpanId")
                            or attributes.get("gen_ai.operation.name") != "invoke_agent"):
                        continue
                    session_id = attributes.get("gen_ai.conversation.id")
                    span_id = record.get("spanId")
                    if not isinstance(session_id, str) or session_id not in self.calls or not isinstance(span_id, str):
                        continue
                    previous = roots.setdefault(session_id, (span_id, attributes))
                    if previous[0] != span_id:
                        ambiguous.add(session_id)
        except (OSError, UnicodeError) as error:
            logging.warning("Could not finish exporting the Copilot trace: %s", type(error).__name__)
        for session_id in ambiguous:
            logging.warning("Multiple Copilot invocation spans for session %s; withholding its usage total", session_id)
            del roots[session_id]
        return {session_id: attributes for session_id, (_, attributes) in roots.items()}

    def write_summary(self, *, complete, operation="Draft"):
        roots = self.export()
        groups = {}
        total = Totals()
        for session_id, call in self.calls.items():
            attributes = roots.get(session_id)
            model = (attributes or {}).get("gen_ai.request.model")
            label = model_label(model) if isinstance(model, str) else call.model
            groups.setdefault((call.stage, label), Totals()).add(attributes, call)
            total.add(attributes, call)

        lines = ["", "### Copilot model usage", "",
                 f"{operation} elapsed: {monotonic() - self.started:.1f} s. "
                 "Usage comes from the root invocation spans in the Copilot trace."]
        if not complete:
            lines.extend(["", f"The {operation.lower()} did not finish. Totals cover only observed calls."])
        if groups:
            lines.extend(["", "| Stage | Model | Traced/started | " + " | ".join(METRICS) + " | Call wall seconds |",
                          "|" + "---|" * (4 + len(METRICS))])
            for (stage, model), totals in sorted(groups.items()) + [(("Total", ""), total)]:
                lines.append("| " + " | ".join([stage, model, *totals.cells()]) + " |")
        else:
            lines.extend(["", "No model requests were recorded."])
        text = "\n".join(lines) + "\n"
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            try:
                with open(path, "a", encoding="utf-8") as summary:
                    summary.write(text)
                return
            except OSError as error:
                logging.warning("Could not write the Actions usage summary: %s", error.strerror)
        print(text, end="", file=sys.stderr, flush=True)
