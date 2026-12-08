# AI usage in workflows

- For direct Copilot SDK calls, capture traces, preferably with the native OpenTelemetry file exporter.
- For workflows that process public data, upload traces as an Actions artifact by default after success or failure. Before uploading, check the whole trace for credentials. Parse its messages so the check includes the prompt and response text.
- Log the stage and call ID before each AI request to identify stalled or interrupted calls even if no trace is uploaded.
- Report AI usage by model and stage in the Actions job summary. Include reported AI credits, input and output tokens, cache-read and cache-write tokens when available, and elapsed time. Reuse a native summary or derive usage from the traces rather than collecting it twice. Mark missing values as unavailable, not zero, and totals with missing calls or values as partial.
- Count Copilot SDK AI units once per root `invoke_agent` span, not again on its child `chat` spans. Request counts and billing multipliers are not AI credits.
