# AI model integrations

Every application call to an AI model must go through `OpenAIService` in `services/openai_client.py`. Use `extract()` for structured data and `converse()` for conversations. This rule applies to reading, parsing, classifying, interpreting, and generating data, including background jobs, retries, provider fallbacks, and tool follow-up turns. Extend the shared transport for a new provider or endpoint so it uses the same audit path.

Keep provider clients, SDK imports, and model API calls inside the shared transport. Each attempt must commit its own `AI_REQUEST_LOG` row before provider access and record its outcome on that row. The shared service saves the exact credential-free request body, input text or structured input, prompt provenance, output, status, and reported usage. An attempt requires a successfully persisted audit row.

Use `PromptStore` to load versioned instructions and supply the feature's `audit_context`. When application validation rejects a returned result, mark the existing `log_id` invalid through `AIRequestLog.mark_invalid()`. The shared transport owns request creation and completion. Verify new integrations with a mocked provider and a temporary SQLite database. See [AI_SETUP.md](AI_SETUP.md) for column semantics and the auditing lifecycle.
