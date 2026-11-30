from datetime import datetime, timezone
import uuid

import pytest

from functions.registration.api import create_app
from functions.registration.service import ApiError, RegistrationService
from functions.registration.store import MemoryStore
from gridgpu.jobs import runner

ADMIN = "test-admin-secret-" * 3
ISSUER = "test-issuer-secret-" * 3
NONCE = "private-installation-nonce-" * 2
HARDWARE = {"gpus": [{"gpuId": "GPU-test", "name": "RTX 2060", "vramTotalMiB": 6144,
                      "vramFreeMiB": 5000}], "os": "Windows", "simulated": False}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 28, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def env():
    store, clock = MemoryStore(), Clock()
    sent = []

    class CapturingMailer:
        def send_token(self, email, token, expires):
            sent.append(token)

    service = RegistrationService(store, CapturingMailer(), ISSUER, clock=clock)
    service.request("p@example.com", "Jordan", "nights", "DE")
    device = service.register(sent[-1], str(uuid.uuid4()), NONCE, HARDWARE)
    service.review(device["deviceId"], True)
    status = service.approval_status(device["deviceId"], NONCE)
    return service, status["deviceId"], status["credential"], store


def test_submit_claim_report_round_trip(env):
    service, device_id, credential, _ = env
    job = service.submit_job("busybox", ["echo", "hi"], gpu_index=0, tier=None)
    assert job["status"] == "pending"

    claimed = service.claim_job(device_id, credential)
    assert claimed["jobId"] == job["jobId"]
    assert claimed["command"] == ["echo", "hi"]
    assert claimed["gpuIndex"] == 0

    service.report_job(device_id, credential, job["jobId"],
                       stdout="hi\n", stderr="", exit_code=0, gpu_check="0, RTX 2060, GPU-x")
    final = service.job_status(job["jobId"])
    assert final["status"] == "completed"
    assert final["stdout"] == "hi\n"
    assert final["gpuCheck"].startswith("0, RTX 2060")


def test_job_claimed_only_once(env):
    service, device_id, credential, _ = env
    service.submit_job("busybox", ["true"], gpu_index=None, tier=None)
    first = service.claim_job(device_id, credential)
    second = service.claim_job(device_id, credential)
    assert first["jobId"]
    assert second == {}


def test_report_requires_matching_device(env):
    service, device_id, credential, _ = env
    job = service.submit_job("busybox", ["true"], gpu_index=None, tier=None)
    service.claim_job(device_id, credential)
    with pytest.raises(ApiError) as error:
        service.report_job(str(uuid.uuid4()), credential, job["jobId"], "", "", 0, "")
    assert error.value.status in (401, 404)


def test_failed_exit_code_marks_job_failed(env):
    service, device_id, credential, _ = env
    job = service.submit_job("busybox", ["false"], gpu_index=None, tier=None)
    service.claim_job(device_id, credential)
    service.report_job(device_id, credential, job["jobId"], "", "boom", 1, "")
    assert service.job_status(job["jobId"])["status"] == "failed"


def test_runner_pins_gpu_and_isolates_network(monkeypatch):
    calls = []

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return FakeProc()

    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(runner.subprocess, "run", fake_run)

    result = runner.run_job("busybox", ["echo", "hi"], gpu_index=3)
    assert result["exitCode"] == 0
    # The job command must pin GPU 3 and disable networking.
    job_cmd = calls[0]
    assert "--gpus" in job_cmd and "device=3" in job_cmd
    assert "--network" in job_cmd and "none" in job_cmd
    assert job_cmd[-3:] == ["busybox", "echo", "hi"]


def test_runner_reports_missing_docker(monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    result = runner.run_job("busybox", ["true"], gpu_index=0)
    assert result["exitCode"] == 127
    assert "docker is not installed" in result["stderr"]
