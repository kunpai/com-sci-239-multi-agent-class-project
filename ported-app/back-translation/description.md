# Added enforcement

## Query your own usage pool

Records: Before wrapped check_usage, reads the caller identity supplied by local dispatch and the pool supplied in the tool arguments.

Rules: Allow check_usage when pool equals the caller. Explicitly deny a different pool before querying, even if the pool does not exist. This applies to everyone, including the CEO; ancestors have no exception.
A missing pool supplies no Allow and blocks the call unless framework validation fails first. Raw MCP and direct Python usage calls bypass this gate and accept a supplied caller; this restriction relies on local dispatch identity.

## Limit file and memory access to local callers

Records: Before read_file or memory, reads the caller's tier from app state established by setup or hire. After a non-error result, the original dispatcher labels the caller private, including after a memory save acknowledgment.

Rules: Explicitly allow local callers and explicitly deny cloud callers before either tool runs. Apply the same condition across roles, paths and all memory actions, including add, even when the original tool would return an error.
An absent or unrecognized tier supplies no Allow and blocks the call. Content is not inspected; every successful file read receives the private label. Raw MCP and direct Python calls bypass both this gate and its label producer.

## Block website access by private holders

Records: Before get_website, reads cumulative caller/task labels from the host. Non-error read_file and memory results produce private; directed messages and hire inheritance can relay it. After any non-error website result, the original dispatcher adds untrusted, including for non-2xx status.

Rules: Allow get_website, but any private label for this caller/task explicitly denies it before URL validation or HTTP effects, even for a public URL. Without that label this gate allows the original fetcher; neither URL text nor absence of a label establishes that private data is absent.
Labels persist across conversations for the same caller/task until trace reset. Messages equal to done or failed after trimming whitespace suppress outgoing labels in either direction without clearing the holder's labels.
ask_agent observation does not block private messages to existing cloud agents. Receipt labels are applied before transport succeeds, so failed delivery can overstate exposure. Raw MCP/Python calls and unobserved relays escape acquisition or gating.

## Compare usage completion with the deciding turn

Records: Before hire_agent, reads the deciding think event sequence recorded after model completion. After wrapped check_usage returns a non-error result containing pool, api_usd, free_mb and model_mb, records its matching tool-event completion sequence and indexes the check.

Rules: Select the latest indexed check for the same caller/task whose returned pool equals the caller and whose sequence precedes the integer deciding turn. A linked completion at or after that turn explicitly denies hiring before effects; ordinary selection already excludes this case.
No eligible check, a missing/non-integer turn, or missing comparison evidence produces no denial here. The unconditional hire Allow remains subject to other denials. A first hire or a hire with only a same-turn check can therefore proceed without prior usage evidence.
Only wrapped successful checks qualify; direct checks do not. Same-task evidence may come from an earlier conversation. Selection requires neither a separate acknowledgment that the model consumed the result nor proof that the indexed history is complete.

## Invalidate usage evidence after your own hire

Records: Before hire_agent, reads the selected usage check and latest indexed hire sequence by this caller in the same task. A wrapped hire is indexed only after a non-error result containing hired and a matching tool event.

Rules: Explicitly deny hiring before effects when this caller's latest indexed hire is strictly later than the selected check's completion. Any prior hire tier counts. Apply this across roles and to either requested tier; equality does not deny.
A missing check, completion or own-hire sequence, or no later own hire, leaves the hire Allow subject to other denials. Usage evidence is selected as described under Compare usage completion with the deciding turn.
Direct hires and effects lacking a confirmed returned success are not indexed and cannot trigger this refusal. Firing an agent does not erase its indexed hire or restore freshness to an older usage check.

## Invalidate usage evidence after any local hire

Records: Before hire_agent, reads the selected usage check and latest indexed same-task hire whose returned tier is local, regardless of caller. The index comes from non-error wrapped hire results containing hired and matching tool events, rather than proposed model strings.

Rules: Explicitly deny before hiring when any indexed local hire in this task is strictly later than the selected check's completion, even for a requested cloud hire. This refusal is independent of the caller's own-hire refusal; either suffices.
Equality, no later local hire, or missing comparison evidence adds no denial; the hire Allow remains subject to other checks. Use the usage selection described under Compare usage completion with the deciding turn. Other actors' cloud hires do not trigger this condition.
Other tasks' local hires cannot invalidate this evidence despite shared memory. Neither direct hires, external loads/unloads nor unobserved concurrency triggers this refusal; missing history does not establish that no intervening hire occurred.

## Compare reservation with checked dollars

Records: Before hire_agent, reads the original budget_usd argument and selected usage evidence. After successful wrapped check_usage, records the returned api_usd, rounded by the app to six decimal USD, and its numeric bounds.

Rules: Before reservation or loading, explicitly deny only if the requested lower bound exceeds the selected check's available upper bound. Compute floor/ceil bounds in 10^-9 USD from exact binary-float values, with no epsilon. Use the usage selection described under Compare usage completion with the deciding turn.
Accept int/float inputs excluding bool, finite after float conversion, only when -(2^63) <= lower <= upper < 2^63. Failed conversion, overflow, invalid values or missing evidence supplies no denial. Equal or overlapping bounds also leave the hire Allow subject to other denials.
Overlapping nano-USD bounds can leave a small real shortfall unblocked. Six-decimal rounding can overstate or understate the historical balance; the current-balance comparison is separate.

## Compare local model size with checked memory

Records: Before hire_agent, classifies the requested model and reads its key after the first slash. After successful wrapped check_usage, records free bytes and configured local model tag sizes, each floored to MiB by division by 2^20, as free_mb and model_mb measurements.

Rules: For a requested local model, explicitly deny before loading if any measurement in the selected usage check matches its model key and exceeds that check's free MiB. Both numbers must be exact Python ints in [-2^63, 2^63-1]. Equality passes; measurements for other models do not count.
Cloud requests, absent checks/keys/models, differently spelled aliases, or missing/invalid numbers add no denial; other hire denials still apply. Use the usage selection described under Compare usage completion with the deciding turn. Missing sizes receive no zero default; loaded models get no exception.
This compares historical measurements taken at different moments, without reserving memory. Tag size does not establish residency or incremental GPU use. Later memory changes, external loads and raw MCP/Python hires escape this comparison.

## Compare reservation with current caller balance

Records: Immediately before hire_agent, reads budget_usd and recomputes the caller's balance: reservation minus own spending and children's holds. Live children hold reservations; fired children hold cumulative subtree spending. setup/hire set reservations, think records returned costs, and fire changes live status.

Rules: For every caller, including the CEO, explicitly deny before creating the ledger record or loading a model only when the requested lower bound exceeds the current balance upper bound. Use the numeric conversion under Compare reservation with checked dollars; missing or overlapping bounds add no denial.
Otherwise this comparison leaves the hire Allow subject to other denials. It delegates float balance arithmetic to the app. It does not gate future provider spending; think charges costs before the added observer acquires the dispatch lock, allowing accounting to race reservations.
Raw MCP reservations also escape the wrapped gate. A hire can change the ledger before loading or mounting later fails, without transactional rollback. Existing MAX_USD is a separate harness guard; model and initialization snapshots only observe effects.

## Block cloud hires by private holders

Records: Before hire_agent, reads cumulative caller/task exposure from the host and classifies the supplied model string as local or cloud. Private-label production and relay are described under Block website access by private holders.

Rules: A private label together with a cloud model tier explicitly denies the new hire before validation or effects, regardless of prompt content, including done or failed. Unknown model strings are still classified by prefix and can be denied before the app reports an unknown model.
A local model, absent private label or missing tier adds no denial; other hire denials still apply. Without a model string no tier is produced. Missing labels do not establish that the prompt is free of private data.
This gate covers new cloud hires. ask_agent messages to existing cloud agents remain unblocked, and raw MCP/Python hires bypass it. Observing message delivery does not inspect or protect message bodies or existing model contexts.

## Block all hires by untrusted holders

Records: Before hire_agent, reads cumulative caller/task exposure. The original dispatcher adds untrusted after any non-error get_website result, regardless of HTTP status or page content; error results add none. Original message and hire inheritance can relay labels.

Rules: Any untrusted label explicitly denies hire_agent before original validation or effects, for every model, tier, role and budget, including zero dollars. Without that label, the hire Allow remains subject to other denials.
The label persists regardless of elapsed time or current context. Messages equal to done or failed after trimming whitespace suppress propagation of both untrusted and private labels without clearing the sender's hiring prohibition.
Messaging existing agents after website access remains unblocked; a missed or exempt relay can leave recipients able to hire. Direct website fetches escape label acquisition, and raw MCP/Python hires bypass this gate.
