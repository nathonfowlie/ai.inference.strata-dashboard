# Strata Dashboard — Requirements & Data Sources

Status: **capture phase complete** — all available data catalogued below. Prune/panel design comes after.

## 1. Data sources

### 1.1 HTTP API (Strata server)

The Strata server exposes a local HTTP API at `http://127.0.0.1:8080`. Endpoints:

| Endpoint | Content | Used for |
|---|---|---|
| `GET /health` | service status, model, max_context, loaded, images | engine status pill |
| `GET /metrics` | **the firehose** — everything below | all panels |
| `GET /v1/models` | OpenAI-compatible model list w/ status + limits | model activity |
| `POST /v1/chat/completions` | OpenAI-compatible chat API | (not needed for dashboard) |

Snapshot captured: `docs/capture/metrics-snapshot.json`, `health.json`, `models.json`.

### 1.2 Log & state files

Strata keeps its logs and config under `~/.local/state/strata/`:

| Path | Content | Notes |
|---|---|---|
| `~/.local/state/strata/launch/qwen4.engine.log` | engine per-request metrics log | ~3 MB, grows fast; **primary log source** |
| `~/.local/state/strata/runtime/launch-qwen4.server.log` | server phase/activity log | per-request phase stream |
| `~/.local/state/strata/runtime/launch-qwen4.host.log` | control-plane log | crash traces (error signal) |
| `~/.local/state/strata/launch/qwen4.json` | launch config | engine args, paths, drafting mode |
| `~/.local/state/strata/runtime/*.ready.json` | readiness record | api_url, instance_id, pid, model_state |

Samples captured: `docs/capture/engine-log-sample.log`, `server-log-sample.log`, `launch-config.json` (paths in the capture rewritten to `$HOME`).

## 2. `/metrics` payload catalog (complete)

### `engine` — static config
model, max_context, version, kv quant, kv_resident, expert_slots, experts, expert_cache_mib, spec, mtp_max, drafting mode, prefill_cap, conversation_cache_mib/slots, arena_mib, pool_workers, pcie_frac, stream_all_min.

### `live` — current in-flight request
state, queued (queue depth), phase (e.g. "reading the prompt"), prompt_tokens, generated, max_tokens, elapsed_s, tok_s, tok_s_mean, prefill_tok_s_mean, reused (cache-hit tokens), tok_s_window_s.

### `requests[]` — per-request history (last ~196 kept)
id, time, duration_s, finish (stop/cancel/…), prompt_tokens, reused, output_tokens, **first_engine_token_s (TTFT)**, prompt_ms, decode_ms, **decode_tok_s**, **hit_rate** (KV cache), pcie_share, ram_blobs/file_blobs, **drafts_offered/drafts_accepted** (spec-decode acceptance), reasoning_recoveries, prompt_read vs prompt_total.

### `conversation_cache`
enabled, budget_mib, slots, parked, bytes, evictions, parks, restores, last_event/last_tokens/last_at, refused (+total), disk tier (files/mib/writes/reads), requests, requests_reused, reused_tokens, prompt_tokens.

### `totals` — cumulative since engine boot (per launch, not persistent)
since (epoch), requests, prompt_tokens, reused, output_tokens, prompt_ms, decode_ms, drafts_offered, drafts_accepted, tool_calls_unread.

**Verified 2026-12-21:** the counters live only in the engine process and reset on every restart — `totals.since` tracks the current launch, the engine log shows 20+ restarts since Dec 16, no metrics state file exists on disk, and live counters were observed *lower* a day after a larger snapshot (188 vs 211 requests). "All-time since first capture" totals must therefore be accumulated **collector-side**: persist deltas across restarts and roll over when `since` jumps forward or `requests` decreases (#2). The append-only engine log could back-fill history, but log parsing is fragile; polling + a local store is the robust path.

### `hardware` — live telemetry
gpu_util, gpu_mem_used/total, gpu_temp, gpu_power/limit, gpu_pcie_gen/width (+max), gpu_pcie_rx_mb/tx_mb, cpu, ram_used/total, disk_read_mb/disk_write_mb, tok_s, tok_s_mean, prefill_tok_s_mean.

### `hardware_static`
gpu_name, gpu_count, cpu_name, cores, threads, sockets, numa_nodes, psutil.

### `history` — 60-sample time series (built-in ring buffers)
gpu_util, gpu_mem_used, gpu_temp, gpu_power, gpu_pcie_rx_mb, cpu, ram_used, disk_read_mb, tok_s, prefill_tok_s_mean.

## 3. Log event types (parse targets)

### Engine log (`strata serve:` lines) — 6 event families
1. **Prompt/decode summary**: `prompt N tokens = N reused + N read in N ms (N tok/s), N generated in N ms (N tok/s), …`
2. **Expert cache**: `decode expert cache hit rate: N% (N hits / N lookups); N more read by the GPU over PCIe…`
3. **KV streaming tiers**: `KV streaming: N% of N block reads hit VRAM, N MiB read from RAM`
4. **Conversation cache**: `parked N tokens…` / `restored N tokens (live|checkpoint)…`
5. **Suffix drafts**: `suffix drafts: N windows, N of N drafts accepted`
6. **Checkpoint pool**: `checkpoint pool: this request took N checkpoint(s)…`

### Server log (`[strata]` lines) — phase stream
`reading the prompt` → `thinking` → `writing a tool call: <tool>` → `tool call complete` → `answering` → `done: N tokens in N s (N tok/s) (stop, cancel=…), expert cache N% hit`

### Host log
Control-plane events; crash traces (e.g. fatal Python errors) → error-rate signal.

## 4. Requirements checklist (user-specified)

| Requirement | Available? | Source |
|---|---|---|
| Token usage | ✅ | `totals`, `requests[]`, logs |
| Cumulative totals since first capture | ⚠️ collector-side | engine `totals` reset per launch (verified 2026-12-21); collector persists deltas across restarts (#2) |
| Latency | ✅ | `first_engine_token_s` (TTFT), `prompt_ms`, `decode_ms`, `duration_s` |
| GPU utilisation | ✅ | `hardware.gpu_util`, mem, temp, power |
| CPU utilisation | ✅ | `hardware.cpu` |
| Network utilisation | ✅ | NIC counters via psutil (installed); Strata itself only exposes PCIe rx/tx |
| Queue depth | ✅ | `live.queued` |
| Per-model activity | ✅ | `/v1/models` status; `requests[]` (single model today, multi-model ready) |
| Cost/usage | ✅ | token totals × user-set $/Mtok rates (dashboard settings screen) |
| Error rates | ✅ derivable | `requests[].finish` values, host.log crashes, `tool_calls_unread` |
| Cache stats | ✅ | `conversation_cache`, expert cache hit rate (logs), KV streaming VRAM/RAM split |
| Where layers live (RAM/VRAM/SSD) | ✅ | KV streaming tiers, expert cache mib, conversation cache disk tier, `hardware.ram/gpu_mem` |
| Expert activation animation | ⚠️ proxy data | no per-expert activation stream; have expert profile (experts/slots), cache residency, per-request hit rates → animate routing pressure, not true per-expert firing |
| Real-time graphs | ✅ | poll `/metrics` (1 Hz) + built-in `history` series |
| Request stats | ✅ | `requests[]` + server-log phase stream |

## 5. Architecture

- **Collector**: small Python poller hitting the Strata `/metrics` endpoint at ~1 Hz,
  tailing the engine/server log files from the Strata state directory, and sampling NIC
  counters via psutil. Base URL + log paths come from local config (git-ignored), never hardcoded.
- **Store**: rolling in-memory history + optional SQLite; raw snapshots kept locally (git-ignored).
- **Frontend**: single self-contained HTML (dark, futuristic), polling the collector's live
  JSON endpoint; real-time graphs.
- **Hero animation**: expert-routing visual driven by expert-cache/draft/hit-rate data (see caveat above).

## 6. Decisions & open items

- ✅ NIC/network stats: collected via psutil (installed).
- ✅ Cost model: user-set $/Mtok rates on the dashboard settings screen (notional cost; local inference has no native billing).
- ⏳ Collector runtime: always-on background process vs on-demand snapshot — leaning always-on.
- ⏳ Dashboard hosting: local file vs small local server — leaning small local server (serves `/api/live`).