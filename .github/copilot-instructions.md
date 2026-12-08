# AI usage in workflows

- When adding or changing a workflow that invokes an AI model, report usage for that run by model and stage. Include AI credits, input and output tokens, cache-read and cache-write tokens when available, and elapsed time. Reuse native reporting, such as GitHub Agentic Workflows' token-usage summary and artifacts, rather than collecting the same data twice.
- For direct model calls, use the SDK or provider's reported metrics. Log usage as each request finishes so completed requests are visible even if the job fails or times out. Summarize available totals in the Actions job summary and label incomplete totals as partial. Mark unavailable values as unavailable, not zero, and distinguish estimated credits from reported usage. A request count or premium-request multiplier is not an AI credit total.
- Log usage metadata only. Never log prompts, responses, or credentials to collect these metrics.
