# AI usage in workflows

- Report AI usage by model and stage in the Actions job summary. Include reported AI credits, input and output tokens, cache-read and cache-write tokens when available, and elapsed time. Reuse a native summary or derive it from OpenTelemetry rather than collecting the same usage twice.
- For direct Copilot SDK calls, prefer the native OpenTelemetry file exporter. Count AI units once per root `invoke_agent` span, not again on its child `chat` spans. Mark missing values as unavailable, not zero, and totals with missing calls or values as partial. Request counts and billing multipliers are not AI credits.
- Log stage and call ID before each request. Upload traces by default for public-data workflows after success or failure when the runner is still available. Check decoded prompts and responses for credentials before upload. Keep content out of job logs and summaries. Never collect or upload credentials, environment dumps, or raw SDK state.

# Model output validation

- Check that structured model output has the expected fields and that its claims match what the workflow can verify independently.
- Give the model one repair attempt for a correctable validation error, including malformed JSON. Share this single attempt across parsing and validation. Provide the specific error and the relevant evidence as data. Let the model correct its response without changing the underlying work or inventing evidence. Handle SDK errors and timeouts separately.
- Apply the same parsing and validation to the repaired response. If either still fails, report the error and do not publish the result.
