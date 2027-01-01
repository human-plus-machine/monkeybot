# 0001: Provider Wire Translation, SDK Client Caching, Prompt Caching, and Token Estimation

- **Status:** Accepted
- **Date:** 2026-12-31
- **Owners:** Monkeybot Providers & Core Runtime
- **Related docs:** [config.md](../../config.md), [features.md](../../features.md), [ollama-local.md](../../ollama-local.md)
- **Supersedes:** None

## Context

Monkeybot supports heterogeneous LLM providers (Anthropic Messages, AWS Bedrock Converse, Vertex AI Gemini, Google AI Studio Developer API, OpenAI, OpenAI-compatible proxies such as NVIDIA NIM / OpenRouter / Fireworks / HuggingFace, Ollama Cloud and Local, and Gemini Live duplex audio) behind a single harness loop. Each vendor imposes distinct wire invariants and failure modes:

- **SDK client pools and env sensitivity:** Async HTTP SDK clients (`openai`, `anthropic`, `google-genai`, Bedrock/Vertex) bind to a specific `asyncio` event loop and read ambient provider env vars (`OPENAI_BASE_URL`, `OPENAI_ORG_ID`, `OPENAI_PROJECT_ID`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `*_CUSTOM_HEADERS`, Vertex/Bedrock vars) inside their constructors. `httpx`'s default 5s `keepalive_expiry` drops warmed startup sockets before the first turn, and `google-genai`'s synchronous `close()` leaves its `aiohttp` async pool open.
- **Sampling and thinking parameter incompatibilities:** Newer models (Claude Sonnet 5, Opus 4.7+, xAI Grok on Bedrock, thinking-only Gemini models, Anthropic SDK 1.0) reject specific sampling or thinking kwargs (`temperature`, `thinking`, `output_config`, `reasoning_effort`) with HTTP 400 or `TypeError`. YAML 1.1 parses unquoted `off`/`on` as booleans, and auxiliary curator/summarizer calls stall when extended thinking is left enabled.
- **Prompt-cache ceilings and import cycles:** Anthropic Messages and Bedrock Converse allow at most 4 cache breakpoints per request. Placing per-turn volatile system sections (date, memory, skills, verifier) before a breakpoint busts caches every turn, while importing prompt composers from `providers._utils` creates a circular import (`core.context -> core.config.settings -> providers.claude`).
- **OpenAI-compatible proxy quirks:** Chat Completions `tool` rows are text-only and reject intervening `user` rows with HTTP 400; non-image `File` blocks have no wire type; OpenRouter-proxied DeepSeek/Qwen models omit `delta.tool_calls[].index` or stream arguments before `id`/`name`; NVIDIA NIM returns HTTP 200 OK followed by a mid-stream bare `APIError` and emits raw Hermes `<tool_call>` XML in content; OpenAI `prompt_tokens` includes `cached_tokens`; retry sleeps inside a concurrency semaphore starve other callers.
- **Vertex Gemini, Bedrock Converse, Gemini Live, and Ollama differences:** Vertex Gemini 2.5+ strictly validates binary `thought_signature` parts within the active tool loop, rejects stale signatures from earlier turns and `RedactedThinking`, and differs from Google AI Studio Developer API on `CountTokensConfig` and `ToolConfig(include_server_side_tool_invocations=...)`. Bedrock Converse requires history to start with `user` and streams flat `text`/`signature` keys on `ReasoningContentBlockDelta` versus nested `reasoningText` on outbound history. Gemini Live requires 24kHz PCM s16le mono audio, rejects combined `AUDIO+TEXT` modalities, and hangs if tool calls are answered as text. Leftover local `OLLAMA_BASE_URL` values can hijack `ollama-cloud` traffic or leak `OLLAMA_API_KEY`.
- **Token estimation and event-loop stalls:** Counting base64 media bytes inflates image estimates (~340K tokens per 1 MB screenshot), whereas naive `// 4` chars/token undercounts JSON-heavy tool histories. Synchronous `tiktoken`/JSON/content serialization over full histories blocks the single gateway event loop.

## Decision

1. **Parallel Provider Protocols & Closed ContentBlock Contract (`core/llm/provider.py`, `core/llm/context_overflow.py`, `core/types/content_blocks.py`):**
   - Keep `Provider` (turn-based streaming) and `RealtimeProvider` (persistent duplex audio) as separate parallel protocols. Annotate `Provider.stream` as a synchronous method returning `AsyncIterator[ProviderEvent]` so async-generator implementations satisfy strict mypy; require `count_input_tokens` to mirror stream payload shape; treat `ToolInputDelta` as opaque concatenable JSON fragments; pass `ProviderCallHints` (`cache_retention` `short`/`long`/`none` and per-call `max_tokens`) only to opted-in providers.
   - Keep `ContentBlock` as a closed camelCase-wire / snake_case-Python discriminated union (unknown tags raise `ValueError`, opaque `ToolRequest.metadata` round-trips vendor signatures). Restrict outbound tool schemas to `ToolDef.to_model_schema()` while keeping `parallel_safe`, `read_only`, and `doom_loop_exempt` strictly harness-internal.
   - Classify context overflow solely from explicit provider rejections (HTTP 400/413 or status-less errors matching known overflow phrases)—never from local token estimates and never from rate-limit errors even when their text mentions tokens.
2. **Per-Event-Loop SDK Client Cache (`providers/_sdk_client.py`):**
   - Cache up to 4 SDK clients per `(endpoint_key, event_loop)` keyed by a digest of relevant constructor env vars (`sdk_env`), never reusing clients bound to closed loops or constructed outside a loop.
   - Construct clients outside the cache lock (avoiding cross-thread stalls), never close evicted slots while in-flight streams may reference them, configure OpenAI-compat `httpx` pools with 1000/100 limits and extended keepalive shared between warm-up and stream, and tear down via `close()` (OpenAI/Anthropic) and `aclose()` (`google-genai`) in `aclose_sdk_clients()` / `clear_sdk_clients()`.
3. **Two-Tier Sampling Capabilities & Thinking Policy (`providers/model_capabilities.py`):**
   - Maintain a longest-prefix fast-path table (`UNSUPPORTED_SAMPLING_PARAMS`, `MAX_OUTPUT_TOKENS`) paired with a runtime pre-first-event strip-and-retry safety net (`iter_stream_with_param_retry`) that caches rejected `(provider, model, value)` tuples per value so config reloads retry new values. Never retry after the first yielded event.
   - Filter kwargs against installed Anthropic SDK signatures, request `display="summarized"` on Claude 5+, require `temperature=1` with manual extended thinking only when supported, normalize YAML 1.1 booleans in `normalize_reasoning_effort`, and suppress extended thinking on auxiliary curator/summarizer calls.
4. **4-Breakpoint Prompt Caching (`providers/_utils.py`):**
   - Import volatile system-section headings from the import-free `core.prompts.headings` leaf; split system prompts into a cached stable prefix block and an uncached volatile tail block (omitting blank blocks Converse rejects).
   - Place breakpoints within the 4-slot budget: system prefix (1) + last tool (1) + last two non-tail conversation turns (2), skipping tail-only user messages so checkpoints never land on ephemeral context tails. Support `short` (5m TTL) and `long` (1h TTL, 2x input write pricing for Claude).
5. **OpenAI-Compatible Wire Translation & Retry Isolation (`providers/_openai_compat.py`):**
   - Defer image blocks inside tool results and append one merged synthetic `user` row after all `tool` rows for that message; extract PDF text off-thread with sha256-keyed bounded caching (or emit explicit cannot-read placeholders); drop `Thinking`/`RedactedThinking` blocks.
   - Correlate index-less or id-repeating tool deltas via `id_to_slot` without collapsing parallel calls or dropping pre-name argument chunks; withhold raw Hermes `<tool_call>` XML incrementally via `_ToolCallSpanScanner` (fail-open on unparseable/truncated spans; structured calls take precedence).
   - Subtract `cached_tokens` from OpenAI `prompt_tokens`; track retry budgets independently per failure kind; classify bare mid-stream `APIError("Internal server error")` as retryable only before the first chunk; hide raw upstream exception bodies via `__cause__`; release `_provider_semaphore` before sleeping backoff.
6. **Vertex/AI Studio Gemini, Bedrock Converse, Gemini Live, Ollama & Pricing (`gemini.py`, `_bedrock_converse.py`, `gemini_live.py`, `ollama.py`, `pricing.py`):**
   - **Gemini:** Define the active tool loop from the most recent non-`functionResponse` user turn onward; store binary `thought_signature` as `b64:`-prefixed base64 and restore raw bytes (or literal UTF-8 bytes for `skip_thought_signature_validator`) on replay; strip signatures from earlier turns; omit `RedactedThinking`; preserve stream insertion order so signatures remain on the first `functionCall`; emit tool calls before usage; cap HTTP requests at 900s; validate `ThinkingLevel` against installed SDK enums and default to budget `-1` on thinking-only models. Omit `ToolConfig(include_server_side_tool_invocations=...)` on Vertex AI, and on AI Studio `count_tokens` fold system instructions into user contents while adding local tool-schema token estimates.
   - **Bedrock Converse:** Prepend a synthetic `(continued)` `user` message if history does not start with `user`; parse flat `text`/`signature` keys on streaming `ReasoningContentBlockDelta` while emitting nested `reasoningText` outbound.
   - **Gemini Live:** Fix I/O to 24kHz PCM s16le mono; request `AUDIO` modality with `output_audio_transcription`; send `end_audio_turn` on push-to-talk release; answer tool calls via `send_tool_response` with `INTERRUPT` scheduling; signal interruption with empty turn-complete client content; loop `receive()` across turns; synthesize an assistant turn boundary when tool calls arrive without `turn_complete`.
   - **Ollama & Pricing:** Isolate `ollama-cloud` (always `https://`, ignores localhost URLs) from `ollama-local` (ignores cloud URLs, never forwards `OLLAMA_API_KEY`, local-only deduplicated KV pre-warm). Resolve pricing with precedence built-in < mtime-cached `monkeybot.yaml` (pinned agent root wins over cwd) < `register_model_pricing`, using longest-match + exact-id tiebreaker.
7. **Token Estimation, Zero-Copy Byte Budgets & Event-Loop Slicing (`providers/_utils.py`):**
   - Bill images at flat pixel estimates (`IMAGE_TOKEN_ESTIMATE` / `_IMAGE_URL_TOKEN_ESTIMATE = 1000`), never base64 length.
   - Use 3.0 chars/token plus clamped EMA feedback (`_estimate_correction` in `[0.5, 4.0]`) for Bedrock/Vertex fallback counts; pre-load `cl100k_base` at import (swallowing offline failures) and run `tiktoken` off-thread; compute conservative ASCII JSON byte sizes without copying large base64 payloads; fail closed (`raise_if_oversized=True`) on send while staying non-raising on token counting; yield the event loop between messages in `request_bytes_sliced` and `_messages_to_contents_sliced`.

## Alternatives considered

- **Single shared SDK client without loop/env keying:** Rejected because `aiohttp` sessions crash across closed loops and env rotations or base-URL changes would silently reuse stale credentials/endpoints.
- **Hardcoding sampling rules without runtime strip-and-retry:** Rejected because newly released models frequently change supported kwargs faster than table updates.
- **Duplicating volatile heading literals in `providers._utils`:** Rejected after past wording edits silently drifted markers and pushed volatile sections into cached prefixes.
- **Unifying `Provider` and `RealtimeProvider` into one protocol:** Rejected because persistent duplex audio sessions and turn-based HTTP streams share almost no lifecycle invariants.

## Consequences

### Positive

- High prompt-cache hit rates on Anthropic and Bedrock Converse without circular imports.
- Resilient streaming across non-conformant OpenAI-compatible hosts, strict Vertex Gemini signature checks, and newly released models.
- Zero event-loop stalls during full-history serialization, PDF extraction, or token counting, and zero cross-mode credential leaks on Ollama.

### Negative

- Provider adapters carry vendor-specific translation branches that require dedicated wire-level unit and cassette tests to keep aligned with upstream SDK updates.
- Evicted SDK clients remain open until garbage collected so active streams are never aborted mid-flight.

### Follow-up

- Track remaining vendor workarounds (e.g. Fireworks/OpenRouter EMA calibration, hardcoded NVIDIA concurrency cap, Bedrock Converse `thinking_budget` forwarding) under **Providers & Gateway** in [comment-excuses.md](../../comment-excuses.md).

## Validation

- Run `uv run --no-sync pytest tests/unit/providers tests/unit/core/llm tests/unit/core/types -q` (covering `test_sdk_client_reuse.py`, `test_anthropic_cache.py`, `test_gemini_usage.py`, `test_openai_compat_usage.py`, and capability/pricing suites).
- Run T3b wire-cassette replay tests under `regression/t3/`.
