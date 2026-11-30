"""Docker-sandboxed job runner.

Runs an arbitrary job INSIDE a container pinned to one GPU. The container both
isolates the (untrusted) job and binds it to a specific device via
`--gpus device=<index>`. A separate `nvidia-smi` run in the same container
returns gpuCheck -- evidence of which GPU the job actually saw.

TRUSTED-ONLY proof of concept: resource/network limits below are a floor, not a
complete sandbox. Do not expose to untrusted donors without a hardened runtime.
"""
import shutil
import subprocess

MAX_OUTPUT = 16000  # keep under the backend's per-field cap


def _clip(value):
    return value[:MAX_OUTPUT] if value else ""


def _docker_base(gpu_index):
    device = f"device={gpu_index if gpu_index is not None else 0}"
    return [
        "docker", "run", "--rm",
        "--gpus", device,       # pin to exactly this GPU
        "--network", "none",    # no network egress from the job
        "--memory", "4g",       # resource ceilings
        "--cpus", "2",
        "--pids-limit", "256",
        "--read-only",          # immutable root filesystem
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",    # drop every Linux capability
        "--user", "65534:65534",  # run as nobody, never root inside
        "--ipc", "none",        # no shared memory with host or other jobs
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",  # writable scratch, no exec
    ]


def _input_env(inputs):
    # Dependency outputs arrive keyed by parent jobId. Env-var names can't contain
    # the hyphens in a UUID, so expose them positionally in a stable (sorted) order:
    # GRIDGPU_INPUT_COUNT plus GRIDGPU_INPUT_<n>_ID / GRIDGPU_INPUT_<n>.
    if not inputs:
        return []
    env = ["--env", f"GRIDGPU_INPUT_COUNT={len(inputs)}"]
    for index, parent_id in enumerate(sorted(inputs)):
        env += ["--env", f"GRIDGPU_INPUT_{index}_ID={parent_id}",
                "--env", f"GRIDGPU_INPUT_{index}={inputs[parent_id] or ''}"]
    return env


def run_job(image, command, gpu_index, timeout=900, inputs=None):
    if shutil.which("docker") is None:
        return {"stdout": "", "stderr": "docker is not installed on this agent",
                "exitCode": 127, "gpuCheck": ""}

    run_cmd = _docker_base(gpu_index) + _input_env(inputs) + [image] + list(command)
    try:
        proc = subprocess.run(run_cmd, capture_output=True, text=True, timeout=timeout)
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired:
        return {"stdout": "", "stderr": f"job exceeded {timeout}s and was killed",
                "exitCode": 124, "gpuCheck": ""}
    except OSError as error:
        return {"stdout": "", "stderr": f"failed to launch container: {error}",
                "exitCode": 126, "gpuCheck": ""}

    # Prove which GPU was visible inside the same pinned sandbox.
    check_cmd = _docker_base(gpu_index) + [
        image, "nvidia-smi", "--query-gpu=index,name,uuid", "--format=csv"]
    try:
        check = subprocess.run(check_cmd, capture_output=True, text=True, timeout=60)
        gpu_check = check.stdout or check.stderr
    except (subprocess.SubprocessError, OSError):
        gpu_check = ""

    return {"stdout": _clip(stdout), "stderr": _clip(stderr),
            "exitCode": code, "gpuCheck": _clip(gpu_check)}
