# AWS RiichiLab 12-hour bounded run

Issue #313 automates one disposable Amazon Linux 2023 EC2 instance for a
12-hour `lisjong-dev` RiichiLab ranked run.

This is an operational smoke, not a Policy-strength evaluation.

## Operator contract

Use short-lived AWS CLI authentication. For the current single-account learning
environment, the recommended local profile is `lisbun-admin` and authentication
is performed with `aws login`; do not create a static access key.

The recommended Issue #313 flow is deliberately staged:

```powershell
aws login --profile lisbun-admin --region ap-northeast-1

# 1. Read-only/live-resource validation. Creates no EC2 execution resource.
.\scripts\aws\start-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -PreflightOnly

# 2. Launch, arm the independent cost fail-safe, submit SSM, then return.
.\scripts\aws\start-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -ArenaRevision <exact-full-sha> `
  -SubmitOnly

# 3. Later, re-authenticate if needed and collect using the emitted state path.
aws login --profile lisbun-admin --region ap-northeast-1
.\scripts\aws\collect-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -StatePath <state.json>
```

`-PreflightOnly` stops before `ec2 run-instances`, writes a secret-safe
`preflight.json`, and records a conservative known-cost estimate using the
independent fail-safe horizon. `-SubmitOnly` returns only after the EC2 instance is SSM
managed, the independent approximately 14-hour cost fail-safe is armed, and the
long-running SSM command has been accepted. It writes recovery identifiers to
`state.json`.

The collector is intentionally one-shot. If the SSM command is still
`Pending`, `InProgress`, or `Delayed`, it reports status and takes no
termination or teardown action. Run it again later. If the command has completed
successfully, it recovers the verified secret-safe summary, persists it before
teardown, and then verifies termination and residue cleanup.

The launcher uses AWS CLI only. It does not require AWS Console automation,
shared-browser control, SSH, a static access key, or a local RiichiLab token.
The original synchronous mode (no staged switch) remains available, but the
staged flow is preferred for the 12-hour run because local shell and login
lifetime are no longer part of the remote execution path.

Run this only after the automation PR containing these scripts has been merged.
By default the launcher resolves the current `main` commit and the EC2 bootstrap
checks out that exact full revision.

## Reused AWS resources

The launcher expects the known-good Issue #305 baseline unless explicit
overrides are supplied:

- region: `ap-northeast-1`
- IAM role: `lisjong-riichilab-smoke-ec2`
- security group: `lisjong-riichilab-smoke-305`
- secret: `lisjong/riichilab/lisjong-dev-token`
- instance type: `t3.small`

These names are not trusted merely because they exist. The launcher checks the
live resources before starting a ranked run.

The security group must have zero inbound rules. The instance role must be able
to read the intended secret and must not pass the launcher's deny-probe secret
simulation. The launcher reads IAM simulator per-resource decisions from
`ResourceSpecificResults`, matching the current AWS response contract for
multi-resource simulation. The resulting EC2 instance requires IMDSv2 and uses
SSM instead of inbound SSH.

## Live spectating (opt-in, Issue #381)

A run can be watched live in a browser without opening any inbound path:

```powershell
.\scripts\aws\start-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -ArenaRevision <exact-full-sha> `
  -SpectatePort 8765 `
  -PlayRevision <lisjong-play-full-sha> `
  -SubmitOnly

# In another terminal, after submit (requires the AWS Session Manager plugin):
.\scripts\aws\watch-riichilab.ps1 -AwsProfile lisbun-admin -StatePath <state.json>
# then open http://localhost:8765/
```

```text
EC2 (security group inbound 0, no SSH)
  python -m lisjong_play.riichilab_html --continuous ... --port 8765
    ├─ Arena run_continuous_ranked_cli (token holder, same summary output)
    └─ live viewer bound to 127.0.0.1:8765 only
PC: aws ssm start-session AWS-StartPortForwardingSession
      portNumber=8765, localPortNumber=8765 -> http://localhost:8765/
```

- `-PlayRevision` defaults to the current lisjong-play `main`. The launcher
  reads that revision's `pyproject.toml` and refuses to continue unless it pins
  exactly `-ArenaRevision`. This check also runs with `-PreflightOnly`.
- The bootstrap checks out lisjong-play at the exact revision. It requires
  every lisjong-play dependency to be an internal pin equal to this Arena
  revision or to Arena's own `lisjong` / `lisjong-engine` pins. Only then does it
  install lisjong-play with `--no-deps`.
- Arena stays the verified, clean, editable checkout, so durable record
  provenance still resolves `lisjong_arena_revision`. `environment_verify` and
  `pip check` run afterwards, all before the token is fetched. The viewer code
  runs inside the token-holding process, so any mismatch fails closed.
- The runner log contains the same Arena summary lines, so
  `aws_run_verify` verifies records, token absence, and `duration_reached`
  exactly as without spectating.
- The viewer binds to `127.0.0.1` only and accepts only its own `Host`. The
  local and remote port numbers must therefore be equal;
  `watch-riichilab.ps1` always forwards the same number.
- The page shows only the bot seat's player-visible decision state, its
  selected action, and final scores. The page controls move the display only,
  and there is no endpoint that starts or influences a game.
- Stopping the watcher, closing the tab, or losing the SSM session does not
  affect the run. The viewer serves only while the run is active and closes
  with it.
- The operator identity needs `ssm:StartSession` for
  `AWS-StartPortForwardingSession` on the instance. The instance role and the
  security group need no change.

Without `-SpectatePort` the launcher and bootstrap behave exactly as before.

## Stop request and until-stopped participation (Issue #383)

A running run can be told to stop from the PC. Every bot finishes the hanchan
in progress and starts no new one. The records are then verified, and the EC2
instance powers off and terminates:

```powershell
# Participate continuously until a stop request (the fail-safe is the ceiling).
.\scripts\aws\start-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -ArenaRevision <exact-full-sha> `
  -UntilStopped `
  -FailSafeHours 24 `
  -SubmitOnly

# Later: request the stop.
.\scripts\aws\stop-riichilab.ps1 -AwsProfile lisbun-admin -StatePath <state.json>

# After the hanchan in progress has finished: recover the summary and confirm teardown.
.\scripts\aws\collect-riichilab-12h.ps1 -AwsProfile lisbun-admin -StatePath <state.json>
```

```text
stop-riichilab.ps1
  -> confirms the long SSM command is still active
  -> SSM: write "operator" to /var/lib/lisjong-riichilab-313/stop-requested
     (first writer wins; an existing reason is kept)
each bot: continuous_ranked --stop-file .../stop-requested
  -> checked only before starting a new hanchan (or retry)
  -> the hanchan in progress finishes, its durable record is finalized
  -> stopped_reason=stop_requested
bootstrap bot supervisor
  -> waits until every bot of the run has exited
  -> when any bot exits, writes "bot-exited:<name>" (if no reason yet)
     so that the other bots also finish their hanchan and stop
  -> aws_run_verify (stop_requested accepted only if the stop file exists
     and names a known source)
  -> normal teardown timer: poweroff after 5 minutes -> terminate
```

### Several bots on one instance (Issue #386)

One run can launch up to four explicitly configured bots on one instance:

```powershell
.\scripts\aws\start-riichilab-12h.ps1 `
  -AwsProfile lisbun-admin `
  -ArenaRevision <exact-full-sha> `
  -Bot "lisjong-dev=lisjong/riichilab/lisjong-dev-token","lisjong-baseline=<baseline-secret-id>" `
  -UntilStopped -FailSafeHours 24 `
  -SpectatePort 8765 -PlayRevision <lisjong-play-full-sha> `
  -SubmitOnly

# One SSM port-forwarding session per bot you want to watch:
.\scripts\aws\watch-riichilab.ps1 -AwsProfile lisbun-admin -StatePath <state.json> -Bot lisjong-dev          # :8765
.\scripts\aws\watch-riichilab.ps1 -AwsProfile lisbun-admin -StatePath <state.json> -Bot lisjong-baseline     # :8766
```

Configuration:

- `-Bot PROFILE=SECRET_ID` lists the bots in launch order. Nothing is
  discovered implicitly.
- Without `-Bot`, the run is the single `lisjong-dev` bot reading `-SecretId`,
  as before. `-Bot` and `-SecretId` cannot be combined.
- Supported profiles and their explicitly expected Policies are listed in
  `lisjong_arena.riichilab.aws_instance_run.EXPECTED_POLICY_BY_PROFILE`:
  - `lisjong-dev` -> `RiichiResponsePlacementAwareSpeedCallPolicy` (Heuristic
    Development RR; exact parameters in `EXPECTED_PARAMETERS_BY_PROFILE`)
  - `lisjong-baseline` -> `PlacementAwareSpeedCallPolicy`
  - `lisjong` -> `MinimalPolicy`

  The bootstrap checks each profile's runtime Policy and parameters against
  these tables.
- The following are rejected before any credential is fetched:
  - duplicate profiles or secret ids
  - more than four bots
  - an unknown profile
- With `-SpectatePort P`, bot *i* (0-based, launch order) serves its viewer on
  instance port `P + i`. `state.json` records `bots[].spectate_port`, and
  `watch-riichilab.ps1 -Bot` forwards that bot's port (same number locally).

Credentials:

- The instance role must be allowed to read **every** configured secret.
  - The launcher simulates `secretsmanager:GetSecretValue` for each secret and
    keeps the deny-probe check.
  - Extending the role policy for additional secrets is a user-managed
    change.
- Every secret is fetched and validated before the first bot starts. If one
  fails, no bot starts.
- Two bots resolving the same token are rejected.
- No token is exported by the bootstrap. Each bot process receives only its own
  profile's credential variable (for example `LISJONG_BASELINE_BOT_TOKEN`).
  Only the final verifier receives all of them.

Lifecycle:

- There is one stop file per run (instance), shared by every bot.
  - An operator stop asks every bot to finish its hanchan in progress and
    start no new one.
  - When any bot exits, for any reason (stop, duration, failure budget,
    original-game wait bound, crash), the supervisor writes `bot-exited:<profile>` unless a reason is
    already recorded. The remaining bots then finish their hanchan in progress
    and stop.
- Each bot's evidence is isolated under
  `/var/lib/lisjong-riichilab-313/bots/<profile>/`:
  - `records/`
  - `continuous.log`
  - `transport-evidence.jsonl` (Issue #416, without spectate only; see
    "Connection timing evidence" below)
  - `exit_code`
  - `stop_utc`
- After every bot has exited, the following runs:

  ```bash
  python -m lisjong_arena.riichilab.aws_instance_run verify
  ```

  It verifies each bot independently with `aws_run_verify` and scans each
  bot's evidence (including `transport-evidence.jsonl`) for **all** runtime
  tokens of the run. Teardown is armed only
  after that.
- The completion summary is `lisjong-arena-aws-riichilab-instance-run-summary`
  v3. Its fields:
  - `bots[]`: profile, secret id, spectate port, exit code, verification or
    `failure_reason`, and `runner_facts`
  - `stop_request_source`
  - `status`
  - `runner_facts_trimmed`: whether event detail was trimmed to keep the
    summary within `MAX_SUMMARY_JSON_CHARS` (15,000 characters, so that the
    base64 sentinel stays under the 24,000-character SSM stdout limit). The
    cap is a final invariant: the flags themselves are measured.
  - `summary_budget_exceeded`: `true` only when trimming the detail was not
    enough. The run then fails closed: the summary is reduced to status
    `FAIL`, `instance_failure_reason` "instance summary exceeds the size
    budget", and per bot only profile, status, exit code, and a failure
    reason of at most 200 characters.
- `runner_facts` (Issue #404) is read back from each bot's `continuous.log`
  before teardown. It is informational only and never changes PASS / FAIL.
  It keeps a failed bot diagnosable after the instance is gone:
  - `completed_games`, `failed_games`, `final_consecutive_failures`,
    `last_failure_type`, `stopped_reason`
  - `terminal_exception_type` / `terminal_exception_category`: set when the
    runner stopped on a fail-closed exception before its normal summary
  - `transport_failure_event_count` and the latest
    `transport_failure_events` (elapsed seconds, exception class,
    consecutive failure number, backoff seconds, `retry` /
    `failure_budget_exhausted` / `duration_reached` /
    `awaiting_original_game` / `original_game_wait_exhausted`; see
    `docs/continuous-ranked.md` for the Issue #419 original-game wait)
  - `first_transport_failure_event`: the failure that started the sequence,
    kept apart from the latest events
  - Transport diagnostics (Issue #411), per event:
    - `phase`: `connect`, `before_start_game`, or `in_game`
    - `operation`: `connect`, `recv`, or `send`
    - `http_status`: the status of a rejected handshake
    - `close_code_received` / `close_code_sent`: the WebSocket close codes
    - `server_reason_class`: the server's reason (an untyped
      `{"error": ...}` message, a rejected handshake body, or the received
      close reason)
    - `local_close_reason_class`: the reason this client sent
    - `server_reason_excerpt`: a bounded (80 characters), redacted excerpt,
      kept only when explicitly confirmed free of the run's runtime tokens,
      their fragments, and Authorization / Bearer material
    - `requests_received`
    - `last_decision_elapsed_seconds`: how long the most recent
      `request_action` handling took, Policy decision included. It is not a
      decision in flight at the failure.

    The classes are `none`, `same_bot_already_active`,
    `token_or_bot_rejected`, `keepalive_timeout`, and `other`. They are
    keyword-based, because RiichiLab does not document its rejection texts.
    The class is the canonical evidence; `other` together with the excerpt is
    what shows an unknown text. The keywords are provisional, specific
    phrases (for example "already in game", "concurrent connection"; never a
    bare "already"). The observed server signal ("This bot is already
    connected to a game") classifies as `same_bot_already_active`; only that
    class, and only after a mid-game failure, drives a retry decision (the
    Issue #419 original-game wait). Every other class is evidence only.
  - A server error message counts only if it was the last frame received
    before the failure. The transport boundary cuts the raw exception chain
    (`__cause__` / `__context__`), so raw close reasons, handshake bodies, and
    the token do not leave with the error.
  - `timing` (Issue #416), per event: connection timing scalars, or `null`
    when the failure has none (a failed handshake, or a log from an older
    revision). See "Connection timing evidence" below.
  - `transport_failure_phase_counts` / `server_reason_class_counts`
  - `source` shows where the counters came from: `summary`, `terminal`, or
    `events` (the runner was killed before it printed either)

  The runner writes one `continuous-event:` line to stderr for each
  completed game and each retryable transport failure. The line carries
  exception class names only, never messages, payloads, or credentials. The
  verifier copies only allow-listed values that match strict patterns.
- On a failed run, the collector prints one `BOT <profile> runner: ...` line
  per bot with these facts. When the summary has transport diagnostics, it
  also prints `BOT <profile> transport: ...` with the first failure's phase
  and the counts.
- Overall PASS requires every bot to pass. A FAIL summary is still returned. The
  bootstrap then exits non-zero, and the collector saves `completion.json`
  before it terminates the instance.
- A run started from a revision before Issue #386 returns the per-bot
  `bounded-run-summary`. The collector stores it marked `legacy_single_bot`.

### Connection timing evidence (Issue #416)

The first in-game disconnects are `websockets` keepalive timeouts
(`close_code_sent=1011`, `local_close_reason_class=keepalive_timeout`): a PONG
was not *processed* by the event loop within 20 seconds of its PING. Until
Issue #418 the Policy ran synchronously on the same loop, so the timeout could
come from a loop stall, from a late PONG, or from both. Since #418 the Policy
runs on a worker thread and the loop keeps receiving. Each connection keeps bounded, secret-safe
timing evidence to tell these apart:

- A probe task wakes every 0.5 s and records how late it woke up. A lag of at
  least 1 s is kept as an interval `[expected, actual]`: the loop could not run
  in it. The 16 most recent and the 8 largest are kept.
- The last 8 decided `request_action`s: when the frame reader received the
  frame, the decision start / end, the send attempt, the server time budget (`grace_ms`,
  `bank_ms`, `deadline_ms`), and the acks received for it.
- Up to 8 successful keepalive latencies, read from the public
  `connection.latency` when it changes.
- When the connection was last seen `OPEN` and first seen not `OPEN` (the
  close window).
- Counts of `defaulted` / `stale` acks on the connection.

The `continuous-event:` line and `runner_facts.*.timing` carry scalars only:

| field | meaning |
| --- | --- |
| `max_event_loop_lag_seconds` | largest probe lag on the connection |
| `max_lag_ending_in_close_window_seconds` | largest material lag that ended inside the close window; `0` when none; `null` when the window was not seen |
| `material_lag_ended_in_close_window` | whether such a lag exists (`null` when the window was not seen) |
| `max_lag_overlapping_decision_seconds` / `max_lag_outside_decision_seconds` | the largest part of a kept lag covered / not covered by recorded decisions |
| `max_recent_decision_seconds` | the longest of the recent decisions |
| `max_recent_keepalive_latency_seconds` | the largest recent successful keepalive latency |
| `defaulted_acks` / `stale_acks` | ack counts on the connection |

The full rings go to `transport-evidence.jsonl`: one JSON line per transport
failure, at most 32 lines per bot. The first failures are kept. Each line
holds exception class names, fixed vocabularies, and numbers only, with no
server text excerpt. Times are seconds from the connection's own monotonic
origin.

The keepalive PING time and its deadline are not observed. For a keepalive
timeout, `material_lag_ended_in_close_window=true` is consistent with a loop
stall near the deadline. It does not prove that the stall crossed the
deadline: a stall that ended shortly before the close also counts.

How to read one keepalive timeout (indications for the next experiment, not
proof):

- `material_lag_ended_in_close_window=true` with the lag overlapping a
  decision: consistent with synchronous Policy work contributing.
- `material_lag_ended_in_close_window=true` outside any decision: consistent
  with the loop or the process stalling for another reason.
- `material_lag_ended_in_close_window=false` with rising keepalive latencies:
  points at the PONG itself being late or missing (network / server side).

Limits, by construction:

- The keepalive PING time and deadline are not observed. A lag ending in the
  close window is consistent with, but does not prove, a stall across the
  deadline.
- The PONG of the failing PING is never observed. When the timeout fires, the
  PONG may already sit in the socket buffer, and `websockets` discards all
  later input once it fails the connection.
- When a PONG reached the socket cannot be observed in-process. Separating
  the stall from the PONG delay at wire level needs a temporary TCP
  observation.
- A lag is attributed to a decision by interval overlap, not by a flag sampled
  at wake-up.
- The frame reader's receive time is not the wire arrival time.
- Latency samples are change-detected once per probe tick.
- The state is sampled once per tick, so a short `CLOSING` may be seen as
  `CLOSED`.

The spectate viewer (lisjong-play) builds its own runner arguments and writes
no `transport-evidence.jsonl`. Its `continuous-event:` lines still carry the
scalars.

`transport-evidence.jsonl` stays on the instance, like the durable records. A
FAIL run's evidence is read through `runner_facts`, which reaches
`completion.json`.

Notes:

- Spectating requires a lisjong-play revision that pins this exact Arena
  revision. After an Arena change, spectating waits for the matching
  lisjong-play pin update.
- Choose an instance type with enough CPU / memory for the number of bots.
  The default stays `t3.small`.
- RiichiLab matchmaking may seat two of your bots at the same table. This
  cannot be controlled here. Each bot's records stay attributable.

- The stop request works for both modes. A duration-bound run that receives it
  stops early with `stopped_reason=stop_requested`; without it, behavior is
  unchanged (`duration_reached`).
- `-UntilStopped` passes no duration to the runner. It cannot be combined with
  `-DurationSeconds` and requires an explicit `-FailSafeHours` (1-47, limited by
  the SSM `executionTimeout` maximum of 48 hours). The fail-safe still powers the
  instance off at that ceiling even if no stop was requested, and may interrupt
  a hanchan in progress. The preflight cost estimate uses this ceiling.
- A confirmed instance-side failure also arms the five-minute teardown timer
  (Issue #337); see "Failure teardown" below.
- A stop requested before the first hanchan completes verifies with zero
  records (`provenance` is then `null`).
- The verified summary is `schema_version: 2`: `requested_duration_seconds` and
  `cutoff_utc` are `null` for an until-stopped run, and `stop_request_source` /
  `operator_stop_requested` record who requested the stop first. Unrecognized
  stop file content fails verification.
- With `-SpectatePort`, the lisjong-play viewer must forward `--stop-file`
  (lisjong-play#50). With an older viewer the bootstrap fails closed for
  `-UntilStopped` or several bots, and a duration-bound single-bot spectating
  run keeps the stop request disabled.
- `stop-riichilab.ps1` only writes the stop file. It never terminates,
  interrupts, or signals anything; a run that is no longer active is left to
  the collector.

## Normal stop versus cost fail-safe

The two stop mechanisms are deliberately separate.

Normal behavior:

```text
continuous_ranked --duration-seconds 43200
  -> reach the 12h monotonic cutoff
  -> do not start a new game/retry
  -> finish an already-running hanchan
  -> finalize + strict-read its durable record
  -> stopped_reason=duration_reached
```

Emergency cost behavior:

```text
instance-side systemd timer
  -> approximately 14h after arming
  -> systemctl poweroff
  -> EC2 instance-initiated shutdown behavior = terminate
```

The emergency timer is not the normal 12-hour stop and may interrupt work if the
normal path is badly stuck. Its purpose is to prevent an orphaned temporary EC2
instance from continuing to accrue cost.

After a successful strict verification the EC2 bootstrap also arms a separate
five-minute normal-teardown timer. The Windows launcher normally terminates the
instance sooner, but this timer covers a local AWS CLI/SSO disconnect after the
remote run has already passed.

### Failure teardown (Issue #337)

The same five-minute timer is armed when the bootstrap exits non-zero on its
own instance: bootstrap/environment verification, static credential or
secret/configuration blockers, bot failure, and verification FAIL, in
duration-bound and `-UntilStopped` runs alike. A detached (`-SubmitOnly`) run
therefore does not stay billable until collection or the long fail-safe.

```text
bootstrap exits non-zero (after root / AL2023 / fresh work root checks)
  -> runtime secret variables unset
  -> stderr: run: failed exit_code=<n> failure_teardown_armed=5min
  -> poweroff after 5 minutes -> terminate
```

- No PASS summary is produced; the exit code and the secret-safe output stay in
  the SSM command and are recovered with `collect-riichilab-12h.ps1 -StatePath`,
  which accepts an already terminated instance and never resubmits.
- Only the instance itself decides this. Local monitor detachment, an expired
  AWS login, API failures or an unknown remote status never terminate the
  instance (Issue #333).
- Argument, root, OS or non-fresh work root failures happen before the timer
  can be armed (the launcher validates the arguments first). They, and a timer
  that cannot be armed, remain covered by the collector and the independent
  long cost fail-safe, which is unchanged.

The SSM command explicitly overrides `AWS-RunShellScript.executionTimeout`;
the default is only one hour and is not suitable for this run.

## What is verified before live ranked starts

The automation checks, among other things:

- Amazon Linux 2023 / x86_64
- exact detached Arena revision and clean checkout
- Python 3.14
- `environment_verify`
- pinned lisjong / lisjong-engine dependency identity
- RiichiEnv dependency identity
- `lisjong-dev` -> `RiichiResponsePlacementAwareSpeedCallPolicy` and its parameters
- `--duration-seconds` availability
- fresh writable durable-record root
- diagnostic trace not enabled
- no static AWS credential file
- SSM connectivity
- IMDSv2 required
- zero inbound security-group rules
- instance-initiated shutdown behavior = terminate
- independent cost fail-safe armed

The RiichiLab token is retrieved by the instance role from Secrets Manager only
after these runtime checks. The value is not sent in user-data or SSM command
parameters and is not echoed.

## Post-run verification

`lisjong_arena.riichilab.aws_run_verify` strict-loads every published durable
record and checks:

- published record count equals completed-game count
- every record strict-reads
- record identities are unique
- record provenance is consistent
- expected profile / Policy / Arena revision match
- no provenance field is unresolved
- runner stopped because the duration was reached
- exact runtime token bytes are not present
- `Authorization` material is not present
- AWS static credential material is not present

Only a secret-safe JSON summary is returned through SSM stdout. The Windows
launcher writes that verified summary to `completion.json` **before** issuing
teardown API calls, so an SSO expiry after remote PASS does not erase the
already-recovered completion evidence. Raw durable records remain ephemeral for
Issue #313 and are lost when EC2 is terminated. S3 retention is intentionally
outside this issue.

## Local evidence

A successful launcher invocation writes a run directory below:

```text
%LOCALAPPDATA%\lisjong\aws-riichilab-313\<run-id>\
```

When `LISJONG_ARTIFACTS_ROOT` is set, or a `lisjong-artifacts` directory exists
beside the checkout, the default is `aws-riichilab-313\<run-id>\` under that
root instead (#469). `-OutputRoot` still overrides both.

The important files are:

- `preflight.json`: live-resource validation result; preflight-only creates no
  EC2 execution resource
- `state.json`: instance / SSM command recovery identifiers, no secret values
- `completion.json`: secret-safe run + verification + teardown summary
- AWS CLI request JSON used by the launcher, containing configuration but no
  RiichiLab token or AWS static credential

Do not publish the whole local directory blindly. Review evidence before adding
anything to an Issue or PR.

## If local AWS authentication expires

The staged flow does not require the local AWS login session or PowerShell
process to remain alive for 12 hours. The remote SSM command and instance-side
fail-safe continue independently after `-SubmitOnly` returns.

When it is time to inspect or collect the result, authenticate again with the
same short-lived profile and run the collector against the saved `state.json`.
Do not start a second Issue #313 instance merely because local authentication
expired or the terminal was closed.

The instance-side approximately 14-hour fail-safe remains the billing safety
boundary even if collection is delayed.

## Cost notes

The launcher attempts to query the AWS Price List API for the current Tokyo
Linux on-demand hourly price and records an approximate EC2 compute cost.
If the caller lacks Pricing API access, the run can still proceed and the price
field is left unavailable unless `-HourlyPriceUsd` is supplied.

The launcher also accounts for the one in-use public IPv4 address attached to
the temporary EC2 instance. The default is `0.005 USD/hour`, matching the AWS
public IPv4 price at the time this automation was introduced; it can be
overridden with `-PublicIpv4HourlyPriceUsd` if AWS changes the price.

The estimate is not a billing statement. It still excludes EBS/data-transfer
details and any applicable T-family surplus CPU credit charges.

The reused Secrets Manager secret is intentionally retained by default and has
its own recurring charge. IAM roles and security groups themselves do not incur
a standalone hourly charge.

## Scope boundaries

This automation does not create:

- NAT Gateway
- load balancer
- RDS / Aurora
- ECS / Fargate
- ECR
- S3 retention
- Terraform / CDK / CloudFormation resources
- inbound SSH

Those remain separate design decisions.

## R5 Rust版のChampion 2bot試運転

明示的なRust導入と短時間の2bot起動は [#434手順](aws-riichilab-rust-434.md) を参照。
#531以降の既定は `-ShantenBackend rust` で、`-NativeWheelS3Uri` が必須になった。`python` は
lisjong #346でbackendが削除されたため、AWS呼び出しの前に移行案内付きで拒否する。

## 次のrunのための運用メモ（2026-12-13、#571）

11月と12月の12h runで分かったことです。起動・延長・再実行には、毎回ユーザーの個別承認が要ります。

### 起動前

- 対局ログはRiichiLab側でCC BY 4.0として公開される（2026-12-13 09:00 JST以降に終了した対局）。
- `lisjong-dev`の割当は2026-12-13からRR。表示ratingはBotに引き継がれるため、それ以前の成績と
  合算しない。割当の正本は[`riichilab-dev-profile.md`](riichilab-dev-profile.md)。
- 起動前後に両Botの公開rating・対局数を保存し、対局数の差を回収件数と照合する。

### 実行中

- 操作端末のスリープやAWSのログイン期限切れで、端末からの監視は止まる（11月は後半の約7.8時間、
  12月は最長で約1時間40分途切れた）。停止条件の監視はinstance上で動かし、端末側は確認用とする。
- 終了予定の少し前に、ログインが有効か確認する。runが終わると約5分後に電源が切れ、記録も消える。

### 終了時：記録を消える前に取り出す

標準のcollectorが回収するのは集計だけで、詳細記録（`bots/<profile>/records`）は回収しない。
必要なrunでは、次の手順で取り出す。S3やIAMの変更は要らない。

1. 対局中に一度、記録を低優先度（`nice`）で圧縮して試験取得する。
2. SSM Run Commandの終了を検知したら、すぐ最終版を圧縮する。書きかけの記録（`.`で始まる
   directory）、repository、credentialは含めない。
3. instanceのloopbackだけで配信し、`AWS-StartPortForwardingSession`で端末へ取り込んで
   SHA-256を照合する。[観戦](#live-spectating-opt-in-issue-381)と同じ経路を使う。
4. 取り込みが終わってから、collectorを実行する。collectorはinstanceを終了させる。

12月の実績は453半荘で約25 MB、圧縮から照合まで約45秒。手元では、runと同じArena revisionと
lisjong pinの環境で`load_ranked_game_record()`により全件を読み直す。

詳細記録の`start_game.game_uuid`から、対局ごとの公開ログを特定できる。2 Botは同卓することが
あるため（12月は453参加のうち79対局）、半荘数はUUIDで重複を除いて数える。

### サーバーのメンテナンス

RiichiLabは、メンテナンス前に新しい対局の受付を止め、待機中の接続をclose code 1001
（`Server is draining for maintenance`）で閉じる。runnerはこれを通常の接続失敗として数えるため、
連続5回、約6分で`failure_budget_exhausted`となり、runはFAILで終わる。完走済みの記録は失われない。
12月のrunはこれで予定より約13分早く終わった。再起動せず、回収へ進む。

### 対局中の切断

#635の修正で、記録を保存するrunも対局中の切断から元の対局へ復帰できる。回帰テストでは確認済み
だが、修正後の12月のrunでは対局中の切断が起きず、実サーバーでの復帰は未確認。
