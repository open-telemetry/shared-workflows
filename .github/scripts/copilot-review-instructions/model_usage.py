import logging
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic


AI_CREDITS = "Reported AI credits"
API_SECONDS = "API seconds"
METRICS = (AI_CREDITS, "Input tokens", "Output tokens", "Cache-read tokens", "Cache-write tokens", API_SECONDS)


def model_label(model):
    return model if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}", model or "") else "unknown"


def display(metric, value, *, partial=False):
    if value is None:
        return "unavailable"
    if metric == AI_CREDITS:
        text = f"{value / 1_000_000_000:.9f}".rstrip("0").rstrip(".")
    elif metric == API_SECONDS:
        text = f"{value:.3f}".rstrip("0").rstrip(".")
    else:
        text = str(value)
    return text + (" (partial)" if partial else "")


@dataclass
class Totals:
    calls: int = 0
    sums: dict[str, int | float] = field(default_factory=dict)
    missing: set[str] = field(default_factory=set)

    def add(self, values, partial_credits):
        self.calls += 1
        for metric, value in zip(METRICS, values, strict=True):
            if value is None or (metric == AI_CREDITS and partial_credits):
                self.missing.add(metric)
            if value is not None:
                self.sums[metric] = self.sums.get(metric, 0) + value

    def mark_incomplete(self):
        self.missing.update(METRICS)

    def cells(self):
        for metric in METRICS:
            yield display(metric, self.sums.get(metric), partial=metric in self.missing)


class ModelUsage:
    def __init__(self):
        self.started = monotonic()
        self.groups: dict[tuple[str, str], Totals] = {}
        self.total = Totals()

    @contextmanager
    def request(self, stage, configured_model):
        models = set()
        finished = False

        def on_event(event):
            if event.type.value != "assistant.usage":
                return
            data = event.data
            model = model_label(data.model or configured_model)
            models.add(model)
            status = data.ai_credits_status.value if data.ai_credits_status is not None else None
            credits = (data.copilot_usage.total_nano_aiu
                       if data.copilot_usage is not None and status != "unavailable" else None)
            values = (credits, data.input_tokens, data.output_tokens, data.cache_read_tokens, data.cache_write_tokens,
                      data.duration.total_seconds() if data.duration is not None else None)
            partial_credits = status == "partial"
            self.groups.setdefault((stage, model), Totals()).add(values, partial_credits)
            self.total.add(values, partial_credits)
            fields = ", ".join(f"{metric}={display(metric, value, partial=metric == AI_CREDITS and partial_credits)}"
                               for metric, value in zip(METRICS, values, strict=True))
            print(f"AI usage: stage={stage} model={model} {fields}", file=sys.stderr, flush=True)

        try:
            yield on_event
            finished = True
        finally:
            if not finished or not models:
                for model in models or {model_label(configured_model)}:
                    self.groups.setdefault((stage, model), Totals()).mark_incomplete()
                self.total.mark_incomplete()
                reason = "no usage events" if finished else "request interrupted"
                print(f"AI usage: stage={stage} requested_model={model_label(configured_model)} "
                      f"coverage incomplete ({reason})", file=sys.stderr, flush=True)

    def write_summary(self, *, complete):
        lines = ["", "### Copilot model usage", "",
                 f"Draft elapsed: {monotonic() - self.started:.1f} s. "
                 "API seconds sum reported model call durations."]
        if not complete:
            lines.extend(["", "The draft did not finish. Totals cover only observed calls."])
        if self.groups:
            lines.extend(["", "| Stage | Model | Observed calls | " + " | ".join(METRICS) + " |",
                          "|" + "---|" * (3 + len(METRICS))])
            for (stage, model), totals in sorted(self.groups.items()) + [(("Total", ""), self.total)]:
                lines.append("| " + " | ".join([stage, model, str(totals.calls), *totals.cells()]) + " |")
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
