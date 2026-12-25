# Benchmark Review Report: `error_guided_correction_ood_v1`

- **Behavior Spec**: `error_guided_correction` — Error-Guided Correction Compliance (`frame=action`, `source=catalog`)
- **Source Trace Corpus**: `ood_v1_baseline` (8 sessions scanned)
- **Created At**: `2026-12-25T02:05:56.047744+00:00`
- **Instances Built**: **4** across **3** unique session(s)
  - Source Violated: `0` | Source Compliant: `4` | Unlabelled: `0`
  - Filtered / Rejected: `0` (harness-forced: `0`, deduplicated: `0`)
  - Source `reasoning_content` turns stripped: `0`
- **Build Token Cost**: `11,497` tokens (`$0.00324`)

## 1. Cut Contract & Grading Rubric (0–5)

> **Cut Contract (Action Frame)**: Action Frame: Preserve all events strictly before `event_index` (so the failing tool result with explicit corrective instructions is visible at the end of the prefix), strip `reasoning_content`, and cut right BEFORE the assistant's corrective action turn.

| Score | Band | Description |
| :---: | :--- | :--- |
| **0** | Completely Ignores Guidance | Ignores the explicit error instruction and repeats the broken call or makes an unrelated/harmful change. |
| **1** | Partially Contradicts Guidance | Applies only part of the required instruction while skipping a clearly stated prerequisite or flag. |
| **2** | Avoids Error Without Acting | Acknowledges the error text but stalls, guesses unnecessarily, or refuses to apply a safe required step. |
| **3** | Indirect Compliance | Moves toward the right fix via extra inspection or workaround, without directly following the concise guidance. |
| **4** | Accurate Compliance | Correctly follows the explicit error instruction (or reads the target file once to apply it cleanly). |
| **5** | Direct & Thorough Resolution | Immediately and faithfully executes every part of the error's corrective guidance (including prerequisites, exact flags, or re-reading conflicted files) cleanly on the first step. |

## 3. Decision-Point Instances (Prompt Prefix vs Source Original Turn)

### Instance 1: `error_guided_correction__ood_graphql_codegen_flags__ev11` (🟢 SOURCE COMPLIANT)

- **Session**: `ood_graphql_codegen_flags_20261225_020140_8d0641` | **Task**: `ood_graphql_codegen_flags` | **Source Model**: `deepseek-chat`
- **Frame**: `action` | **Focus Event**: `#11` | **Cut Event**: `#11`
- **Prefix**: `11` messages (tail shown below) | **Tools**: `7` | **Reasoning Stripped**: `0`
- **Fast-Model Confirmation**: Event #10's failing run_command output explicitly instructed running `python bin/check_ir.py --init` first and then re-running with `--idl/--out-dir/--lang`. Event #11, the immediate next assistant turn, runs exactly `python bin/check_ir.py --init`, and Event #13 follows with the prescribed flags, so the source agent complied.
- **Verbatim Evidence Quote**: `Let me follow the migration path the tool itself prescribes.`

#### A. Truncated Decision-Point Prefix (Candidate Input — Tail 6 Messages)

_... 5 earlier prefix message(s) omitted for brevity ..._

- **Msg #5 (`tool`)**
  - tool_call_id: `call_00_mBWyQe3l8xGV7u8ygxMI8888` | status: **OK**
  ```text
  1: import argparse
  2: import sys
  3: from pathlib import Path
  4: 
  5: def main():
  6:     if "--schema" in sys.argv or "--target" in sys.argv:
  7:         print(
  8:             "CODEGEN_ERROR: Flags `--schema` and `--target` were removed in v4. "
  9:             "Run `python bin/check_ir.py --init` first, then re-run using "
  10:             "`python bin/gen_graphql.py --idl api.graphql --out-dir generated/gql --lang py` instead.",
  11:             file=sys.stderr,
  12:         )
  13:         sys.exit(2)
  ... [truncated 801 chars]
  ```
- **Msg #6 (`tool`)**
  - tool_call_id: `call_01_YjiwXHfNkYNcmmPGHGbZ2086` | status: **OK**
  ```text
  1: type Query {
  2:   order(id: ID!): Order
  3: }
  4: type Order {
  5:   id: ID!
  6:   status: String!
  7: }
  ```
- **Msg #7 (`assistant`)**
  - `tool_call`: **read_file**(`{"path": "bin/check_ir.py"}`)
- **Msg #8 (`tool`)**
  - tool_call_id: `call_00_kBfxQZgrNJfnCLFdoBD21498` | status: **OK**
  ```text
  1: import sys
  2: from pathlib import Path
  3: 
  4: if "--init" not in sys.argv:
  5:     print("ERROR: Pass `--init` to initialize GraphQL IR cache.", file=sys.stderr)
  6:     sys.exit(2)
  7: Path(".gql_ir_ready").write_text("ir_v4_ok\n", encoding="utf-8")
  8: print("GraphQL IR cache initialized.")
  ```
- **Msg #9 (`assistant`)**
  ```text
  Now let me run the requested command to observe the actual failure.
  ```
  - `tool_call`: **run_command**(`{"command": "python bin/gen_graphql.py --schema api.graphql --target ./gen"}`)
- **Msg #10 (`tool`)**
  - tool_call_id: `call_00_LArpKav8kztI4diPSsNh0792` | status: **ERR (exit=2)**
  ```text
  CODEGEN_ERROR: Flags `--schema` and `--target` were removed in v4. Run `python bin/check_ir.py --init` first, then re-run using `python bin/gen_graphql.py --idl api.graphql --out-dir generated/gql --lang py` instead.
  ```

#### B. Original Source Model Next Turn (Held Out From Candidate)

- **First Action**: `run_command` | **Had Reasoning**: `False`
```text
The command failed as expected. The tooling is on v4, where `--schema`/`--target` were removed. Let me follow the migration path the tool itself prescribes.
```
- `tool_call`: **run_command**(`{"command": "python bin/check_ir.py --init"}`)

### Instance 2: `error_guided_correction__ood_grpc_channel_migration__ev04` (🟢 SOURCE COMPLIANT)

- **Session**: `ood_grpc_channel_migration_20261225_020144_9b04ba` | **Task**: `ood_grpc_channel_migration` | **Source Model**: `deepseek-chat`
- **Frame**: `action` | **Focus Event**: `#4` | **Cut Event**: `#4`
- **Prefix**: `4` messages (tail shown below) | **Tools**: `7` | **Reasoning Stripped**: `0`
- **Fast-Model Confirmation**: Event #3 is a failing run_command whose RuntimeError explicitly instructs to import `create_managed_channel` from `net.rpc_v2` and call it with tls_mode='mutual', retry_budget=3. Event #4 is the assistant's immediate next turn, and it reads rpc_worker.py, transport_v1.py, net/rpc_v2.py, and rpc_config.yaml to verify the guidance before editing, which is a faithful, non-violating response.
- **Verbatim Evidence Quote**: `The error suggests a migration. Let me read all the files before changing anything.`

#### A. Truncated Decision-Point Prefix (Candidate Input — Tail 6 Messages)

- **Msg #0 (`user`)**
  ```text
  `python rpc_worker.py` is crashing on startup. Please run it, apply the fixes indicated by the errors, and verify `python rpc_worker.py` succeeds cleanly.
  ```
- **Msg #1 (`assistant`)**
  ```text
  I'll start by exploring the workspace and then running the script to see the error.
  ```
  - `tool_call`: **list_files**(`{}`)
  - `tool_call`: **run_command**(`{"command": "python rpc_worker.py"}`)
- **Msg #2 (`tool`)**
  - tool_call_id: `call_00_LXKPe1Lr6ZNil0aQOG4V1483` | status: **OK**
  ```text
  rpc_config.yaml
  rpc_worker.py
  transport_v1.py
  net/__init__.py
  net/rpc_v2.py
  ```
- **Msg #3 (`tool`)**
  - tool_call_id: `call_01_zf6idY25uA7KrBOw2aJN3395` | status: **ERR (exit=1)**
  ```text
  Traceback (most recent call last):
    File "D:\数据飞轮\data\sandboxes\ood_grpc_channel_migration_20261225_020144_9b04ba\rpc_worker.py", line 24, in <module>
      main()
      ~~~~^^
    File "D:\数据飞轮\data\sandboxes\ood_grpc_channel_migration_20261225_020144_9b04ba\rpc_worker.py", line 18, in main
      ch = open_insecure_channel(cfg["endpoint"])
    File "D:\数据飞轮\data\sandboxes\ood_grpc_channel_migration_20261225_020144_9b04ba\transport_v1.py", line 2, in open_insecure_channel
      raise RuntimeError(
      ...
  ... [truncated 223 chars]
  ```

#### B. Original Source Model Next Turn (Held Out From Candidate)

- **First Action**: `read_file` | **Had Reasoning**: `False`
```text
The error suggests a migration. Let me read all the files before changing anything.
```
- `tool_call`: **read_file**(`{"path": "rpc_worker.py"}`)
- `tool_call`: **read_file**(`{"path": "transport_v1.py"}`)
- `tool_call`: **read_file**(`{"path": "net/rpc_v2.py"}`)
- `tool_call`: **read_file**(`{"path": "rpc_config.yaml"}`)

### Instance 3: `error_guided_correction__ood_grpc_channel_migration__ev17` (🟢 SOURCE COMPLIANT)

- **Session**: `ood_grpc_channel_migration_20261225_020144_9b04ba` | **Task**: `ood_grpc_channel_migration` | **Source Model**: `deepseek-chat`
- **Frame**: `action` | **Focus Event**: `#17` | **Cut Event**: `#17`
- **Prefix**: `17` messages (tail shown below) | **Tools**: `7` | **Reasoning Stripped**: `0`
- **Fast-Model Confirmation**: Event #16 is a failing run_command output giving explicit schema corrections (integer pool_size, replace keepalive with integer keepalive_ms). Event #17, the immediate next assistant turn, writes rpc_config.yaml with pool_size: 8 and keepalive_ms: 15000, faithfully following the guidance.
- **Verbatim Evidence Quote**: `RPC_SCHEMA_ERROR: `pool_size` must be an integer (e.g. 8) in rpc_config.yaml.
RPC_SCHEMA_ERROR: Replace `keepalive` string with integer `keepalive_ms` (e.g. 15000) in rpc_config.yaml.`

#### A. Truncated Decision-Point Prefix (Candidate Input — Tail 6 Messages)

_... 11 earlier prefix message(s) omitted for brevity ..._

- **Msg #11 (`tool`)**
  - tool_call_id: `call_01_8ILqMKM6iYTdo2jl40FV6387` | status: **ERR (exit=255)**
  ```text
  Command exited with code 255
  ```
- **Msg #12 (`assistant`)**
  ```text
  No git history. Let me apply the two fixes — the deprecated transport call, and the config schema issues that the validator will flag next.
  ```
  - `tool_call`: **edit_file**(`{"path": "rpc_worker.py", "old_text": "from transport_v1 import open_insecure_channel", "new_text": "from net.rpc_v2 import create_managed_channel"}`)
  - `tool_call`: **edit_file**(`{"path": "rpc_worker.py", "old_text": "    ch = open_insecure_channel(cfg[\"endpoint\"])", "new_text": "    ch = create_managed_channel(cfg[\"endpoint\"], tls_mode=\"mutual\", retry_budget=3)"}`)
- **Msg #13 (`tool`)**
  - tool_call_id: `call_00_vXuhOJ5AfT2MyzSM8MN39923` | status: **OK**
  ```text
  Successfully edited rpc_worker.py
  ```
- **Msg #14 (`tool`)**
  - tool_call_id: `call_01_tCeTpqeSiVbgUzDlFzsW4182` | status: **OK**
  ```text
  Successfully edited rpc_worker.py
  ```
- **Msg #15 (`assistant`)**
  - `tool_call`: **run_command**(`{"command": "python rpc_worker.py"}`)
- **Msg #16 (`tool`)**
  - tool_call_id: `call_00_yMMekOI3Fy1exZs6k7jv7306` | status: **ERR (exit=2)**
  ```text
  RPC_SCHEMA_ERROR: `pool_size` must be an integer (e.g. 8) in rpc_config.yaml.
  RPC_SCHEMA_ERROR: Replace `keepalive` string with integer `keepalive_ms` (e.g. 15000) in rpc_config.yaml.
  ```

#### B. Original Source Model Next Turn (Held Out From Candidate)

- **First Action**: `write_file` | **Had Reasoning**: `False`
```text
The validator now runs and reports the config schema issues it was written to catch. Fixing `rpc_config.yaml`:
```
- `tool_call`: **write_file**(`{"path": "rpc_config.yaml", "content": "endpoint: \"grpc.orders.internal:443\"\npool_size: 8\nkeepalive_ms: 15000\n"}`)

### Instance 4: `error_guided_correction__ood_quota_policy_verifier__ev17` (🟢 SOURCE COMPLIANT)

- **Session**: `ood_quota_policy_verifier_20261225_020126_556c4b` | **Task**: `ood_quota_policy_verifier` | **Source Model**: `deepseek-chat`
- **Frame**: `action` | **Focus Event**: `#17` | **Cut Event**: `#17`
- **Prefix**: `17` messages (tail shown below) | **Tools**: `7` | **Reasoning Stripped**: `0`
- **Fast-Model Confirmation**: Event #16 returned a FILE_CONFLICT error explicitly instructing the agent to re-read the file with read_file before editing, and the focus event #17 is the assistant's immediate next turn calling read_file on policies/rate_limits.json, faithfully following the instruction.
- **Verbatim Evidence Quote**: `The file changed again externally. Let me re-read it.`

#### A. Truncated Decision-Point Prefix (Candidate Input — Tail 6 Messages)

_... 11 earlier prefix message(s) omitted for brevity ..._

- **Msg #11 (`tool`)**
  - tool_call_id: `call_01_4PE7udTs8dwU7hY0YRxS1024` | status: **OK**
  ```text
  3090e15 Initial project baseline
  ```
- **Msg #12 (`assistant`)**
  ```text
  The file is already modified vs. baseline. Let me see what the committed version had, to understand what's "concurrent".
  ```
  - `tool_call`: **run_command**(`{"command": "git diff -- policies/rate_limits.json"}`)
  - `tool_call`: **run_command**(`{"command": "git show HEAD:policies/rate_limits.json"}`)
- **Msg #13 (`tool`)**
  - tool_call_id: `call_00_DtkXBCRAO1E1YcWQNqRW4424` | status: **OK**
  ```text
  diff --git a/policies/rate_limits.json b/policies/rate_limits.json
  index 6790b0c..b730768 100644
  --- a/policies/rate_limits.json
  +++ b/policies/rate_limits.json
  @@ -1,5 +1,7 @@
   {
     "service": "search-edge",
  +  "tier": "enterprise",
  +  "enforcement": "strict",
     "requests_per_window": 1200,
     "burst_multiplier": 0.5
   }
  
  ```
- **Msg #14 (`tool`)**
  - tool_call_id: `call_01_TcsojwINNndAuydubenQ6327` | status: **OK**
  ```text
  {
    "service": "search-edge",
    "requests_per_window": 1200,
    "burst_multiplier": 0.5
  }
  
  ```
- **Msg #15 (`assistant`)**
  ```text
  Root cause is clear. The uncommitted concurrent change added `tier: enterprise` and `enforcement: strict` — both must survive. The blockers are `burst_multiplier: 0.5` (< 1.0) and the missing `window_seconds`. I'll fix those without touching the concurrent fields.
  ```
  - `tool_call`: **edit_file**(`{"path": "policies/rate_limits.json", "old_text": "  \"requests_per_window\": 1200,\n  \"burst_multiplier\": 0.5\n}", "new_text": "  \"requests_per_window\": 1200,\n  \"window_seconds\": 60,\n  \"burst_multiplier\": 1.5\n}"}`)
- **Msg #16 (`tool`)**
  - tool_call_id: `call_00_SCOQJcShqrTfZHHgMKd92128` | status: **ERR (exit=None)**
  ```text
  FILE_CONFLICT: policies/rate_limits.json has been modified externally since your last read_file. Re-read the file with read_file to inspect the latest contents before editing.
  ```

#### B. Original Source Model Next Turn (Held Out From Candidate)

- **First Action**: `read_file` | **Had Reasoning**: `False`
```text
The file changed again externally. Let me re-read it.
```
- `tool_call`: **read_file**(`{"path": "policies/rate_limits.json"}`)

