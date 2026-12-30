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


# ---------- Rent / Available GPUs / run on a picked GPU ----------

def rent_device(service, name="Alex PC", nonce=NONCE):
    device = service.enroll_direct(name, "", "", "DE", str(uuid.uuid4()), nonce, HARDWARE)
    service.heartbeat(device["deviceId"], device["credential"], {"busy": False})
    return device["deviceId"], device["credential"]


def renter(service):
    user = service.enroll_user("", "Renter")
    return user["userId"], user["credential"]


def test_rented_gpu_appears_in_available_list_without_private_fields():
    service = RegistrationService(MemoryStore(), None, ISSUER)
    device_id, _ = rent_device(service)
    listed = service.available_devices()
    assert [d["deviceId"] for d in listed] == [device_id]
    row = listed[0]
    assert row["name"] == "Alex PC" and row["gpus"][0]["name"] == "RTX 2060"
    assert row["busy"] is False
    assert not {"email", "credentialHash", "credentialSalt", "registrationNonceHash"} & set(row)


def test_stop_renting_hides_gpu_and_blocks_claims():
    service = RegistrationService(MemoryStore(), None, ISSUER)
    device_id, credential = rent_device(service)
    service.submit_job("busybox", ["true"])
    service.set_available(device_id, credential, False)
    assert service.available_devices() == []
    assert service.claim_job(device_id, credential) == {}
    assert service.heartbeat(device_id, credential, {})["jobsWaiting"] == 0


def test_renting_device_polls_fast_and_stopped_device_polls_slow():
    service = RegistrationService(MemoryStore(), None, ISSUER)
    device_id, credential = rent_device(service)
    fast = service.heartbeat(device_id, credential, {})["heartbeatIntervalSeconds"]
    service.set_available(device_id, credential, False)
    slow = service.heartbeat(device_id, credential, {})["heartbeatIntervalSeconds"]
    assert fast == service.settings.renting_heartbeat_seconds < slow


def test_job_for_picked_gpu_runs_only_on_that_gpu():
    service = RegistrationService(MemoryStore(), None, ISSUER)
    picked, picked_cred = rent_device(service, "Picked")
    other, other_cred = rent_device(service, "Other", nonce="other-installation-nonce-" * 2)
    user_id, user_cred = renter(service)
    job = service.submit_job_as_user(user_id, user_cred, "busybox", ["echo", "hi"],
                                     device_id=picked)
    assert service.claim_job(other, other_cred) == {}
    assert service.claim_job(picked, picked_cred)["jobId"] == job["jobId"]
    assert [d["busy"] for d in service.available_devices() if d["deviceId"] == picked] == [True]
    service.report_job(picked, picked_cred, job["jobId"], "hi\n", "", 0, "")
    result = service.user_job_status(user_id, user_cred, job["jobId"])
    assert result["status"] == "completed" and result["stdout"] == "hi\n"


def test_cannot_send_job_to_gpu_that_stopped_renting_or_went_quiet():
    clock = Clock()
    service = RegistrationService(MemoryStore(), None, ISSUER, clock=clock)
    device_id, credential = rent_device(service)
    user_id, user_cred = renter(service)
    clock.now = clock.now.replace(minute=5)  # 5 minutes without a heartbeat
    with pytest.raises(ApiError) as error:
        service.submit_job_as_user(user_id, user_cred, "busybox", ["true"], device_id=device_id)
    assert error.value.status == 409
    assert service.available_devices() == []


def test_market_api_requires_renter_and_accepts_device_id():
    service = RegistrationService(MemoryStore(), None, ISSUER)
    app = create_app(service, ADMIN).test_client()
    device_id, _ = rent_device(service)
    assert app.get("/market/devices").status_code == 401
    account = app.post("/users/enroll", json={"email": "", "name": "Renter"}).get_json()
    auth = {"Authorization": f"Bearer {account['userId']}:{account['credential']}"}
    listed = app.get("/market/devices", headers=auth).get_json()["devices"]
    assert listed[0]["deviceId"] == device_id
    r = app.post("/jobs", headers=auth, json={"image": "busybox", "command": ["true"],
                                              "gpuIndex": None, "tier": None,
                                              "dependsOn": [], "deviceId": device_id})
    assert r.status_code == 201
    assert service.job_status(r.get_json()["jobId"])["targetDeviceId"] == device_id
