# GPUHive / BIT GPU — MVP Architecture

This document describes the system **as it exists today**. Diagrams are written in
[Mermaid](https://mermaid.js.org/) and render automatically on GitHub.

- **Today:** a Firebase backend coordinates everything (device registration,
  approval, presence, and the job DAG). Small results pass between jobs through
  the backend.
- **Later (BIT GPU direction):** the backend shrinks to a thin coordinator that
  only holds *the map* (the DAG + who-has-what), while bulk result data moves
  **peer-to-peer** and never through a central store.

---

## 1. Big picture — who talks to whom

```mermaid
flowchart TD
    Owner["Owner (you)<br/>admin secret"]
    Participant["Participant / donor<br/>runs gridgpu"]

    subgraph Backend["Firebase backend (Cloud Function: registration_api)"]
        Service["RegistrationService"]
        FS[("Firestore — the MAP<br/>devices / jobs / registrationTokens")]
        Service --- FS
    end

    GPU["Donor's GPU machine<br/>runner.run_job()"]

    Owner -->|"approve devices, submit jobs (/admin/*)"| Service
    Participant -->|"register + nonce"| Service
    Service -->|"6-digit email code"| Participant
    Participant -->|"heartbeat, claim/report jobs"| Service
    Participant --> GPU
    GPU -->|"sandboxed job: --network none, pinned --gpus device=N"| GPU
```

---

## 2. Device lifecycle — install to running jobs

```mermaid
sequenceDiagram
    participant P as Participant
    participant B as Firebase backend
    participant O as Owner

    P->>B: POST /requests (email, name...)
    B-->>P: emails 6-digit code (15 min, single use)
    P->>B: POST /devices/register (code, deviceId, nonce, hardware)
    B-->>P: status = pending_approval
    O->>B: review in /admin
    alt approved
        B->>B: issue credential hash, status = approved
        P->>B: GET /devices/{id}/approval (nonce)
        B-->>P: credential
        loop every ~5 min
            P->>B: heartbeat
            P->>B: claim_job -> run -> report
        end
    else rejected
        B-->>P: status = rejected (no credential, stop)
    end
```

---

## 3. The job DAG — dependencies and parallelism

Jobs may declare `dependsOn: [jobId, ...]`. A job with unfinished parents starts
**blocked**; once every parent **completes**, its outputs are gathered as inputs
and it flips to **pending** so a device can claim it. If a parent **fails**, its
children fail too (they never run with missing input).

### Job state machine

```mermaid
stateDiagram-v2
    [*] --> pending: submit, no unfinished parents
    [*] --> blocked: submit, has unfinished parents
    blocked --> pending: all parents completed<br/>(inputs gathered)
    blocked --> failed: a parent failed
    pending --> assigned: device claims (atomic)
    assigned --> completed: report exit 0
    assigned --> failed: report exit != 0
    completed --> [*]
    failed --> [*]
```

### Why independent jobs run in parallel

```mermaid
flowchart TD
    A["A"] --> B["B"]
    A --> C["C"]
    B --> D["D"]
    C --> D

    B -. claimed by .-> D1["Device 1 / GPU"]
    C -. claimed by .-> D2["Device 2 / GPU"]
```

`B` and `C` share no edge between them, so after `A` completes they are both
`pending` at the same time and get claimed atomically by **different devices**.
`D` needs **both** `B` and `C`, so it waits for the slower one.

---

## 4. Trust boundary — what crosses where

```mermaid
flowchart TB
    subgraph Trusted["TRUSTED"]
        Owner2["Owner (admin secret)"]
        BE["Firebase backend"]
        FS2[("Firestore — the MAP only:<br/>DAG, device + job records,<br/>small stdout passed parent to child")]
        Owner2 --- BE
        BE --- FS2
    end

    subgraph Host["SEMI-TRUSTED — donor host"]
        Client["DeviceClient<br/>(trusted courier on the host)"]
        subgraph Sandbox["Docker sandbox"]
            Job["UNTRUSTED job code<br/>--network none, --cap-drop ALL,<br/>--read-only, GPU pinned<br/>inputs via GRIDGPU_* env"]
        end
        Client --- Sandbox
    end

    BE -->|"credential-authed HTTPS"| Client
```

**Rule today:** intermediate results are small and flow through the backend as
`stdout`. The untrusted job itself is network-isolated — only the trusted
`DeviceClient` talks to the backend.

---

## What the MVP does / does not do

**Does:** device registration + owner approval, heartbeats/presence, a job DAG
with dependencies, automatic `blocked -> pending` transitions, parallel claiming
across devices, failure propagation, GPU-pinned sandboxed execution,
**lease-based requeue of jobs abandoned by a dead donor** (see below).

**Does not yet:** peer-to-peer transfer of large results (currently small stdout
through the backend), true GPU/VRAM state snapshot + mid-job migration (future
phase, see below), container image allow-listing. These are the next phases
toward the BIT GPU vision.

---

## 5. Fault tolerance

### Built now — lease + requeue

A donor is a volunteer's machine: it can quit, crash, or lose power mid-job. The
backend protects against a job getting stuck forever in `assigned`:

- On claim, a job is stamped with `leaseExpiresAt = now + job_lease_seconds` and
  its `attempts` counter is incremented.
- On the next `claim_job` from any device, the backend first reclaims stale jobs:
  any `assigned` job whose lease has expired is considered abandoned.
- If the job still has attempts left (`attempts < job_max_attempts`), it returns
  to `pending` and another device re-dispatches it. Its gathered dependency
  `inputs` are preserved, so no recomputation of parents is needed.
- If attempts are exhausted, the job is marked `failed` (exit 124), and its
  blocked children fail too — the same failure propagation as a normal failure.

This runs lazily on each claim, so no background sweeper process is required on
serverless Firebase. Defaults: `job_lease_seconds = 1800`, `job_max_attempts = 3`.

```mermaid
sequenceDiagram
    participant D1 as Device 1 (dies)
    participant B as Backend
    participant D2 as Device 2

    D1->>B: claim_job  (job -> assigned, lease set, attempts=1)
    Note over D1: crashes / quits<br/>never reports
    Note over B: lease expires
    D2->>B: claim_job
    B->>B: reclaim: lease expired, attempts<max<br/>job -> pending
    B-->>D2: same job (inputs preserved, attempts=2)
    D2->>B: report result -> completed
```

This matches GPUnion's own fallback for stateless jobs: *"the process simply
involves requeuing and redispatching the job."*

### Future phase — true GPU state snapshot + migration

GPUnion's stronger mechanism periodically snapshots **CPU + memory + GPU VRAM +
filesystem** so a long-running job can resume on another node from the last
checkpoint (they report 94% successful migration). This is **not built** and is a
substantial, hardware-specific effort. Capturing it here so the design is not
lost:

- **Tooling:** CRIU for CPU/memory/process state; NVIDIA `cuda-checkpoint` to
  freeze and dump GPU/VRAM state; a container runtime configured for checkpoint
  (e.g. `docker checkpoint` / containerd with CRIU).
- **Storage:** snapshot blobs must live somewhere both the dying and resuming
  node can reach. In the central phase this is backend-adjacent storage; in the
  BIT GPU phase it would be the peer-to-peer encrypted blob layer.
- **Conflicts with the current sandbox to resolve first:** `--read-only`,
  `--network none`, `--user nobody`, and `--cap-drop ALL` all interfere with
  checkpoint/restore and will need carefully scoped exceptions.
- **Why it slots on top of what exists:** the `attempts` tracking and
  re-dispatch path built for lease+requeue is exactly the hook a resume-from-
  checkpoint flow would plug into — a reclaimed job would restore from its latest
  snapshot instead of restarting from scratch.
- **Honest cost:** OS/driver-specific, hard to unit-test without real GPUs, and
  GPUnion itself falls back to plain requeue when snapshotting is not possible.
  Lease + requeue is the 90%-value, 10%-cost piece and is what ships first.
