# RFC: prompt applicability and prompt-scoped activation monitor results

Some probes are trained on the last position of a prompt with a particular
framing. Native scoring already returns the score at that position as row zero,
the first row of a monitor's `scores`, once generation commits its first output
token. A client that builds the prompt itself can read that row today. This
proposal is for clients that need the server to establish whether the probe
applies to the prompt it executed, and to report that once.

An earlier draft (#57098) checked the prompt in the tokenizer process. That
needed per-request tokenizer state, a monitor policy interface with an identity
handshake across processes, and a new opt-in and response map defined across
the engine and the HTTP endpoint. This draft checks the token IDs the scheduler
executed, inside the monitor's own commit hook, where those IDs and row zero
already meet.

It edits no engine core file and adds no request field, CLI flag or model
forward. What it does add:

- an optional `prompt_readout` block in a probe checkpoint;
- a `prompt` object inside the monitor's existing response entry;
- one optional field on the monitor's own IPC chunk.

It covers native scoring. The sidecar's scorer process is a later surface,
sketched near the end. The engine still only computes and reports scores:
`prompt.status` says whether the declared readout is available, not whether the
content is risky. Callers keep thresholds and actions, and tokens are never
held back.

Terms used below:

- **Engine core** is everything outside the three monitor packages:
  `sglang/srt/activation_monitors/`, `sglang_activation_monitor_core/` and
  `sglang_activation_monitor_sidecar/`.
- The **commit hook** is `HostMonitorOutput.consume_request`, which the
  scheduler calls after it commits a step's tokens.
- The **formatter** is `format_monitor_output`, which the tokenizer process
  calls to build `meta_info.activation_monitors`.
- A row's **validity bit** is the per-monitor flag that travels with its
  scores. A cleared bit is a `null` row.

## Declaring a readout

A linear probe's `config.json` may declare the framing under which its
last-prompt score is meaningful, in token IDs:

```json
{
  "prompt_readout": {
    "prefix_token_ids": [1],
    "suffix_token_ids": [11, 1503, 1561, 10],
    "min_prompt_tokens": 8,
    "max_prompt_tokens": 8192
  }
}
```

The IDs are illustrative. `suffix_token_ids` is required and non-empty: the
executed prompt must end with these IDs. The other fields are optional. Bounds
are inclusive and count every executed prompt token. The prefix and suffix may
not overlap, so a prompt shorter than both together is too short. Loading fails
for an empty suffix, a negative ID, a bound below one, a minimum above the
maximum, a maximum below the combined prefix and suffix length, or an unknown
key. The readout is always the last prompt position; other positions or
aggregations would be new fields later.

- **Operator-controlled.** The readout is checkpoint content. A request cannot
  supply or select it, and the monitor launch config stays
  `{"checkpoint": ...}`.
- **Part of the probe's identity.** The config digest covers every key of
  `config.json`, so declaring a readout changes the digest with no identity
  code change.
- **Pinned revision.** A checkpoint that declares a readout must set
  `base_model.revision`; `base_model.id` may stay `null`. Token IDs mean
  nothing against an unpinned vocabulary.
- **Linear probes only, and never silently ignored.** Native and sidecar
  loading share one `LinearCheckpoint` schema today. The block is accepted by a
  native-only subclass in `activation_monitors/linear.py`, and the shared
  schema is unchanged. MLP checkpoints and the scorer therefore keep rejecting
  the block as an unknown field, and a checkpoint that declares a readout
  cannot also be used for sidecar scoring until the scorer can report it.
  Monitors built by any other factory, including the MLP factory and custom
  factories, cannot declare a readout in this version.

`LinearMonitor` always sets `prompt_readout`, to the block or `None`, and the
runtime reads it only from `LinearMonitor` instances. The `ActivationMonitor`
protocol is unchanged.

The schema, the reason codes and a pure `evaluate(readout, token_ids)` live in
a new `sglang_activation_monitor_core` module with no torch or engine imports,
so the scorer and client code can reuse them later.

## Evaluation

The commit hook already runs in the scheduler process with the live request in
hand. At the commit whose `output_index` is zero, once per request that set
`return_activation_monitors`, it checks each declared readout against
`Req.origin_input_ids`. Those are the IDs the scheduler executed, after
tokenization, session reconstruction and multimodal padding.

The hook records `ok` or the first reason that matches in the table under
"Prompt result". It writes the result before it validates the score tensors and
never changes it afterwards, so a request that is retracted and commits row
zero again keeps its first result. As defence in depth, the runtime flags a
forward output as prefill when the forward is neither a decode nor a
speculative verify, and the hook reports `readout_check_failed` if row zero
comes from an unflagged forward. No supported mode is known to do that.

A session request is checked on its reconstructed prompt, the full sequence the
model conditioned on. Nothing records whether session reconstruction changed
the input, because the check sees the result.

Truncation is the one case the check cannot see through. It keeps the head of
the prompt, and the kept head can itself end with the required suffix. So a
checkpoint that declares a readout fails to load when `--allow-auto-truncate`
is on. `score_extraction_token_id` rejects requests under that flag, and the
decisions route rejects image requests under it, both because truncation moves
the scored position. The readout rule is stricter: it refuses the server, so a
deployment that needs the flag cannot serve such a checkpoint. It sits in
`create_monitor_runtime`, next to the existing check that the served model has
a revision, and like that check it fails in the scheduler process after the
model has loaded. It cannot live in `validation.py`, which sees launch
arguments but not checkpoint contents.

## Transport and cost

The result crosses from the scheduler to the tokenizer process in a new
optional field on `MonitorOutputChunk`, `prompt_status`. It holds one byte per
configured monitor, in descriptor order, and is sent on chunks that start at
token zero, the rule `descriptors` already follows. It is absent when no
configured monitor declares a readout. A byte is "not declared", "pending",
`ok` or a hook reason. The hook sets it to pending when it first sees the
request, which may be a forward that commits nothing, such as a middle prefill
chunk or a zero-token finish. A request that reaches a forward but never
commits a token therefore still tells the formatter which monitors declare a
readout. Row zero and its validity bit are not changed.

Three costs do not show in a diff of core paths:

- **IPC payload.** `MonitorOutputChunk` is defined in the monitor package but
  travels inside the engine's batch output structs. Every chunk gains one
  optional field, which is empty unless the chunk starts at token zero and a
  readout is declared.
- **Scheduler thread.** The commit hook runs there for each request of every
  batch in which at least one request opted in. The check runs once per
  opted-in request and compares at most the declared prefix and suffix, not the
  whole prompt.
- **Reads of scheduler state.** The check reads four `Req` members:
  `origin_input_ids`, `finished_reason`, `lora_id` and the property
  `resumable_by_rebootstrap`. The engine already maintains that property to
  mean that a request can be recomputed from its token IDs alone. It is false
  for multimodal inputs, input embeddings and positional embedding overrides,
  so the check keeps no second copy of that list. It is still a denylist: a
  future request feature that changes what is executed without changing the
  token IDs passes until the property is extended. The formatter reads
  `meta_info["finish_reason"]`.

A failure inside the check is logged once and reported as
`readout_check_failed`, and generation continues. Under `SGLANG_IS_IN_CI` it is
raised instead, as `RequestRetirer.abandon` does, so a renamed `Req` attribute
fails CI instead of turning every result into `unavailable`.

`CODEOWNERS` has no entry for the monitor packages, so the implementation PR
requests the `managers` owners explicitly.

## Prompt result

A monitor whose checkpoint declares a readout gains a `prompt` object inside
its existing entry under `meta_info.activation_monitors`:

```json
{
  "probe": {
    "outputs": [{ "name": "risk", "score_type": "logit" }],
    "status": "ok",
    "scores": [[1.7], [2.1]],
    "prompt": { "status": "ok", "scores": [1.7] }
  }
}
```

`prompt.scores` is row zero, in the order of `outputs`. `prompt.status` is `ok`
only when the readout applies and row zero is non-null in the same response or
stream chunk. Otherwise the token-aligned rows are untouched and the object
carries a reason:

```json
{ "prompt": { "status": "unavailable", "reason": "suffix_mismatch" } }
```

Reasons are a closed set, decided in two places. The commit hook decides at the
row-zero commit, and the first row that matches wins. `aborted` must stay
first, because the scheduler has already released an aborted request's
multimodal inputs when the hook runs.

| Hook reason | Meaning |
| --- | --- |
| `aborted` | The request had finished as aborted when row zero committed. This covers a request the scheduler rejected at intake and ran as a one-token placeholder, where row zero does not score its prompt, and a request aborted while its last prefill forward was in flight |
| `unsupported_input` | Multimodal inputs, input embeddings or positional embedding overrides: the token IDs do not describe what was executed |
| `adapter_active` | The request runs a LoRA adapter; the probe is pinned to the base model |
| `prompt_too_short` | Below the declared minimum, or shorter than the prefix and suffix together |
| `prompt_too_long` | Above the declared maximum |
| `prefix_mismatch` | The executed prompt does not start with the declared IDs |
| `suffix_mismatch` | The executed prompt does not end with the declared IDs |
| `readout_check_failed` | The check raised, or row zero did not come from a prefill forward |

The formatter turns the byte into the `prompt` object:

| Byte | Row zero | Result |
| --- | --- | --- |
| A hook reason | Any | `unavailable` with that reason |
| `ok` | Non-null | `ok` with `scores` |
| `ok` | Null | `unavailable` with `missing_or_nonfinite_scores` |
| Pending, request finished | Not committed | `unavailable` with `aborted` if the finish reason is an abort, otherwise `no_output_token` |

With `stream: true` the prompt result appears once, in the chunk whose rows
include row zero. Like monitor rows it is a one-time delta even when the
stream's text is cumulative, so a client must read that chunk and not only the
last one. If the request finishes without committing a token, the result
appears in the terminal chunk instead. A zero-token request therefore reports
`no_output_token` and adds no forward; `max_new_tokens: 1` returns a result
from the same single prefill.

Unchanged: requests without the opt-in, monitors without a declared readout,
token offsets, delivery cadence, and row zero itself.

When no monitor chunk reaches the tokenizer process there is no prompt result
and no reason, and `activation_monitors` is `{}`. Examples are a request
aborted in the queue or between prefill chunks, and one rejected before it runs
a forward. A non-streaming request that the scheduler aborts with an error
status returns only the HTTP error. None of these needs extra cleanup: the
status bytes live in the request's existing monitor buffer. A client that
requires a prompt result treats absence as not established.

## Execution modes

Native end-to-end tests cover only cold prefill (a single request, a batch and
a stream) and zero-token output today, and they check shapes and stream
equality, not which position row zero scores. The other rows come from reading
the code, and the validation below adds them. If validation shows that a mode
cannot identify row zero for the full prompt, the first version does not report
`ok` in it. A mode fixed at launch, such as a speculative algorithm, chunked
prefill or the radix cache, refuses a checkpoint that declares a readout. A
condition that varies per request, such as a session turn, a retracted request
or a parallel sample, gets its own `unavailable` reason.

| Mode | Prompt result |
| --- | --- |
| Cold prefill, partial prefix reuse | Row zero is the last row of the final prefill forward |
| Full prefix hit | The cache match stops one token short of the prompt, so the last prompt token is always forwarded again |
| Chunked prefill | Middle chunks commit nothing; checked when the final chunk commits |
| EAGLE, EAGLE3, STANDALONE, DFLASH | Prefill is an ordinary target forward; verify commits start at row one |
| Sessions | Checked on the reconstructed prompt |
| `n > 1`, batch requests | One result per sample or item |
| Retraction | The first result is kept |
| Zero output tokens | `no_output_token` |
| Hybrid Mamba models such as Nemotron-H | Served once #57108 adds residual capture for the model; native scoring has no KV pool restriction |
| PD, Rust frontend, OpenAI endpoints, gRPC | Native scores are already rejected or unreachable; see the scorer surface |

## What the engine establishes

Established:

- The token IDs the scheduler executed satisfy the readout's rules.
- The score is the committed row at their last position, from a prefill
  forward.
- The readout comes from the same `config.json` as the probe.
- The served model's revision equals the checkpoint's `base_model.revision`.
  That is a commit hash for a Hub snapshot and the operator's `--revision`
  label for a local directory.

Not established:

- How text became those IDs. Clients may submit IDs directly, and the
  activation depends only on the weights and the executed IDs, so tokenizer and
  chat-template identity are out of scope.
- That the prompt is the one the client meant to send.
- Which checkpoint produced the result. The response carries no monitor
  identity, and weights are compared with a digest only when the checkpoint
  sets `weights_sha256`.
- That earlier turns of a streaming session ran without an adapter. A streaming
  session reuses KV from earlier turns, and the hook sees only the current
  turn's `lora_id`.
- Bit-identical scores across cache states, which the guide already disclaims.

## What replaces the four invasive changes

| Earlier draft | This draft |
| --- | --- |
| Tokenizer request state; truncation and session flags | No `TokenizerManager` change. The check runs on executed IDs in the commit hook. Truncation is refused at monitor load; sessions need no flag |
| Monitor policy interface, tokenizer fingerprint, startup handshake | The readout is checkpoint content, loaded and checked in one process, and covered by the existing config digest and revision check |
| Score provenance across processes | Row zero and its validity bit, unchanged. Provenance is the first commit, from a prefill forward. One byte per monitor per request; no per-row metadata |
| New opt-in and one-time field across engine and HTTP | The existing opt-in. The formatter adds one object inside the monitor's entry; no `Engine`, HTTP, proto or parity-list change |

## Footprint

An implementation changes:

- `sglang_activation_monitor_core/prompt_readout.py` (new): the schema, the
  evaluator and the reason codes.
- `sglang/srt/activation_monitors/linear.py`: the native-only checkpoint
  subclass, the rule that a declared readout needs `base_model.revision`, and
  `LinearMonitor.prompt_readout`.
- `sglang/srt/activation_monitors/runtime.py`: collect the declared readouts,
  pass them and the prefill flag along with the forward output; the
  auto-truncation rule.
- `sglang/srt/activation_monitors/output.py`: check at the row-zero commit,
  carry the status bytes, write the `prompt` object.
- The guide, including a client-side recipe for callers that build their own
  prompts. Two existing statements need qualifying: a null or omitted
  `base_model.revision` is not allowed once a readout is declared, and
  zero-token output is no longer only an empty score list.
- Tests under the monitor test directories, plus IPC round-trip and splitter
  cases in the existing manager unit tests.

Not changed: the shared checkpoint schemas, the `ActivationMonitor` protocol,
`MonitorIdentity`, and the sidecar package.

Acceptance gate: `git diff --name-only <base>...HEAD` lists only paths under
`python/sglang/srt/activation_monitors/`,
`python/sglang_activation_monitor_core/`, `docs/` and `test/`, where `<base>`
is the iris commit the branch starts from.

## Later: the scorer surface

Native scoring comes first because the motivating probe (#57108) is a linear
probe on Nemotron-H, and sidecar scoring cannot bind that model on the default
memory path. It requires an MHA full-token KV pool, and hybrid Mamba models get
a different one.

The scorer is the natural second surface. For a stateless probe the existing
wire already gives it what the commit hook reads: the executed prompt's token
IDs, the prompt length and the last-prompt score. It can latch the same result
when output row zero is written, whether it scored that position or restored it
from its history store, and serve it as a new `scope=prompt` value, beside
`input` and `output`, on the existing `/v1/monitor_scores` routes. That needs
no engine-core change. PD and OpenAI-endpoint callers would get a prompt
result, and zero-output requests a real score.

This is a sketch, not part of the first implementation. It needs five things
first:

1. The scorer's loader, and the sidecar binding that shares it, accept the
   `prompt_readout` block.
2. The scorer keeps its token list aligned when a request is re-admitted with a
   cached prefix longer than what it has scored, and latches before it clears
   that list.
3. `aborted` overrides a latched result, and a request that completes without
   the row gets a terminal answer.
4. The sidecar binding applies the same auto-truncation rule.
5. The wire marks adapter requests and inputs that token IDs do not describe,
   which is a protocol version bump, or the scorer's reason set omits
   `adapter_active` and `unsupported_input`.

## Not proposed

- A second request flag. The existing flag is threaded through ten engine
  source files and the API parity list.
- A separate result map, or the prompt result without token rows. The nested
  object keeps the result beside the `outputs` it needs and adds no top-level
  `meta_info` key. Prompt-only delivery would be a new client-facing request
  option and would need the same review as any new request field.
- Clearing the row-zero validity bit to signal that the readout does not apply.
  That would turn a valid token-aligned row into null, and the bit cannot carry
  a reason.
- `customized_info` as the transport. It adds the key to unrelated requests in
  the same output batch.

## Before implementation

- Build the first implementation on iris and validate it with the synthetic
  model in the existing end-to-end test. Nemotron-H waits for #57108.
- State the Nemotron-H probe's framing and confirm that a prefix, a suffix and
  length bounds express it. Template variants such as thinking on and off need
  one checkpoint each, and each is a monitor that runs on every forward; a list
  of alternative suffixes would avoid that. A single-turn rule is out of scope
  for the first version: it needs a new field, a new reason and a scan of the
  whole prompt on the scheduler thread.
- Agree on the `prompt` object, the reason set, the chunk field and the
  initially supported modes.
- Validate one eligible and one ineligible prompt, a stream that ends without a
  score, a prompt longer than the prefill chunk size, a warm repeat with a full
  and a partial prefix hit, each speculative algorithm the first version
  accepts, a session turn, `n > 1`, a retracted request and a LoRA request. For
  Nemotron-H, use a context-dependent tap with the radix cache and the prefill
  CUDA graph enabled; the test in #57108 reads row zero at the embedding tap
  with both off.
- Check that responses are unchanged without a declared readout, that the chunk
  field round-trips in both IPC modes and through the multi-tokenizer splitter,
  and that the scorer loader still rejects a checkpoint that declares a
  readout.
- Measure scheduler-thread time in the commit hook and IPC bytes per chunk with
  and without a declared readout.

## Open questions

- Should a zero-token request return the real prompt score? The row is on the
  host when the request finishes, so no forward is needed, but the first
  version reports `no_output_token`.
- Is `adapter_active` right for LoRA requests, or should a probe be able to
  declare the adapters it covers?
- Should the prompt result echo the checkpoint's config digest, so a client can
  tell which readout produced it?
