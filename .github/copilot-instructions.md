# AI usage in workflows

- Report AI usage by model and stage in the Actions job summary. Include reported AI credits, input and output tokens, cache-read and cache-write tokens when available, and elapsed time. Reuse a native summary or derive it from OpenTelemetry rather than collecting the same usage twice.
- For direct Copilot SDK calls, prefer the native OpenTelemetry file exporter. Count AI units once per root `invoke_agent` span, not again on its child `chat` spans. Mark missing values as unavailable, not zero, and totals with missing calls or values as partial. Request counts and billing multipliers are not AI credits.
- Log stage and call ID before each request. Upload traces by default for public-data workflows, with time reserved to flush and upload after a failure. Enable prompt and response capture only when public-data checks guard the uploaded artifact. Keep content out of job logs and summaries. Never collect or upload credentials, environment dumps, or raw SDK state.
