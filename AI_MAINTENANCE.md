# UGM AI Maintenance

Open **UGM → AI Maintenance** at `/ai-maintenance` with an active master profile.
The page resolves the signed login session used by the account bubble and routing,
then rechecks the profile's key ID, user name, active flag and master role in
`USER_KEYS` before returning data, exporting records or activating a prompt.
A missing or stale browser profile does not override a valid signed login.

- **Configurar atividades:** select a routine and an existing activity in the left
  menus, describe the desired behavior, inputs and expected result, and attach
  examples. The assistant asks questions or proposes changes to the name,
  description, prompt or schedule. Review the current/proposed values and prompt
  diff, then choose **Aplicar alterações** or **Descartar proposta**. Sending a new
  message supersedes the previous pending proposal. No activity creation is exposed.
  Deletion deactivates the activity, cancels operational proposals awaiting review,
  and retains its execution/chat history. Edits are blocked during an execution.
  Schedule frequencies are daily, Monday–Friday, weekly with a weekday, and manual;
  deadlines use São Paulo time. These are the existing operational deadlines, not
  an automatic background executor. Prompt edits cannot implement a staged parser,
  change tools/permissions, or enable a mock workflow.
  Conversations and reference examples persist per master key and activity, across
  days, separately from operational routine chats. The latest 60 interactions are
  displayed; the model receives up to 20 recent interactions within 60,000 characters,
  the current configuration/prompt and all active example extracts. The assistant's
  model defaults to its configured prompt or the selected activity's model; the
  model field can override it per request. The versioned assistant instructions are
  available in the prompt catalog under `activity_maintenance/configure_activity`
  after the first request. The existing `OpenAIService.extract` transport supplies
  normal request auditing and usage accounting; the SDK connection module is unchanged.
  Supported examples: TXT, CSV, TSV, JSON, MD, HTML, EML (headers and plain/HTML body),
  and XLSX (arbitrary headers and several sheets, using existing openpyxl dependency).
  Email attachments must be uploaded separately; export Outlook MSG as EML. Send up
  to 5 files per message, at most 10 MB each, with 10 active examples / 25 MB / 100,000
  extracted characters per conversation. Individual extracts stop at 30,000 characters;
  XLSX samples at most 10 sheets × 201 rows × 60 columns, including headers. Extraction
  limits and the actual text sent are visible beside each file. Files are deduplicated
  by content; removing a reference excludes it from future requests and cancels pending
  maintenance proposals. Historical request audits retain their original input.
  Applying changes rechecks the master identity, proposal owner and exact activity,
  prompt, tool and example snapshot inside one SQLite transaction. Conflicts require
  a fresh proposal. Prompt edits fork an activity-specific version so shared prompts
  used by other activities are preserved; previous versions retain their provenance.
- **Usage:** daily and month-to-date totals, input/output tokens, an hourly or daily
  chart, and breakdowns by user, routine/feature, model and user × routine/feature.
  Columns fit the available table width, with wrapped labels and values. Selecting
  a user/routine row filters usage; the combined table filters both together.
  **Inspect matching requests** opens the same scope in the request log.
  Model grouping uses the recorded model; unknown models stay in an Unknown group.
  The combined table counts each routine chat message once by its operational date,
  including messages processed without AI. Multiple model calls and legacy token
  aggregates do not multiply interaction counts. Request-only features such as RFQ
  show **—** interactions because they have no routine chat record. Token totals
  continue to use request start dates, so a call after midnight can fall on the day
  after its originating interaction. Chat-only rows show zero tokens when no AI
  request was made in the selected period; unreported request usage remains **—**.
- **Prompts:** searchable active prompt catalog, instructions, model and comment
  editing, version history, restoring a previous version into a new draft, and a
  review step before activation. Activation retains previous versions, records
  `CREATED_BY`, and applies to future calls. A version check inside the write
  transaction rejects an editor whose active version has changed.
- **Routine chats:** date/user/routine/status/text filters, column selection,
  sorting, server-side paging, a complete interaction inspector, day conversation
  and raw row inspection. Conversation grouping includes activity when available.
- **AI request log:** the same browsing tools, plus model, prompt version, record
  type and missing-usage filters. Inspect the model input, original request,
  model output, error and raw row; open the exact recorded prompt version or
  originating chat. **Back to investigation** restores the previous filters and
  selection.

Chat date filters use `DT_REF`. Request and usage date filters convert request
timestamps into `America/Sao_Paulo`, including the correct local day at midnight.
Opening linked records expands the date range to include every linked request.

Token counts are reported values from `AI_REQUEST_LOG`. Unknown usage stays null
and displays as **—**; reported zero remains zero. Historical aggregates contribute
known tokens without increasing the number of individual model calls. Unknown
historical model and prompt provenance are never assigned to the current prompt.

The original investigation tabs use read-only SQLite connections and do not initialize
or migrate operational tables. The configuration tab lazily adds only
`UGM_ACTIVITY_MAINTENANCE_CHAT` and `UGM_ACTIVITY_MAINTENANCE_FILES` after master
authorization; original files and extracted text stay in SQLite. CSV export includes the entire filtered result and all original
columns, beyond the currently loaded grid page. Text cells that could be interpreted
as spreadsheet formulas are escaped.

Implementation: `pages/ai_maintenance.py`, `assets/ai_maintenance.css`,
`services/ai_maintenance.py`, `services/activity_maintenance.py`,
`services/maintenance_inputs.py`, and the optional concurrency/actor arguments on
`PromptStore.save_version`. Investigation tabs make no AI calls. Configuration chat
uses the existing audited structured-output interface and existing dependencies.

Run in the application's Python environment:

```sh
python -m unittest discover -s tests -p test_ai_maintenance.py -v
python -m unittest discover -s tests -p test_activity_maintenance.py -v
python -m unittest discover -s tests -v
```
