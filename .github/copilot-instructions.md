# AI usage in workflows

- For direct Copilot SDK calls, capture traces, preferably with the native OpenTelemetry file exporter.
- For workflows that process public data, upload traces as an Actions artifact by default after success or failure when the runner is still available. Before uploading, check the whole trace for credentials. Parse its messages so the check includes the prompt and response text. Never collect or upload credentials, environment dumps, or raw SDK state.
- Log the stage and call ID before each AI request to identify stalled or interrupted calls even if no trace is uploaded. Keep prompt and response content out of job logs and summaries.
- Report AI usage by model and stage in the Actions job summary. Include reported AI credits, input and output tokens, cache-read and cache-write tokens when available, and elapsed time. Reuse a native summary or derive usage from the traces rather than collecting it twice. Mark missing values as unavailable, not zero, and totals with missing calls or values as partial.
- Count Copilot SDK AI units once per root `invoke_agent` span, not again on its child `chat` spans. Request counts and billing multipliers are not AI credits.

# Model output validation

- Check that structured model output has the expected fields and that its claims match what the workflow can verify independently.
- Give the model one repair attempt for a correctable validation error, including malformed JSON. Share this single attempt across parsing and validation. Provide the specific error and the relevant evidence as data. Let the model correct its response without changing the underlying work or inventing evidence. Handle SDK errors and timeouts separately.
- Apply the same parsing and validation to the repaired response. If either still fails, report the error and do not publish the result.
