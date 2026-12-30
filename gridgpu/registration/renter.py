"""Renter side: browse the Available GPUs list and run a task on one of them.

The first use silently creates a renter account (no email needed) and keeps its
credential in ~/.gridgpu/renter.json, next to the device's own state.
"""
import json
from pathlib import Path

import requests

from gridgpu.registration.client import (RegistrationError, call_backend, private_json,
                                         validate_api_url)

DEFAULT_IMAGE = "nvidia/cuda:12.4.1-base-ubuntu22.04"


class RenterClient:
    def __init__(self, state_dir, api_url, allow_local_http=False, session=None):
        self.path = Path(state_dir) / "renter.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.api_url = validate_api_url(api_url, allow_local_http) if api_url else None
        if self.state.get("apiUrl") and self.state["apiUrl"] != self.api_url:
            self.state = {}  # an account belongs to one backend; start fresh elsewhere
        self.session = session or requests.Session()
        self.session.trust_env = False

    def _call(self, path, method="POST", data=None):
        auth = f"{self.state['userId']}:{self.state['credential']}"
        return call_backend(self.session, self.api_url, path, method, data, auth)

    def ensure_account(self, name, email=""):
        if self.state.get("userId") and self.state.get("credential"):
            return self.state["userId"]
        value = call_backend(self.session, self.api_url, "/users/enroll",
                             data={"email": email, "name": name})
        if not isinstance(value.get("userId"), str) or not isinstance(value.get("credential"), str):
            raise RegistrationError("Backend returned an invalid account response")
        self.state = {"apiUrl": self.api_url, "userId": value["userId"],
                      "credential": value["credential"], "jobs": []}
        private_json(self.path, self.state)
        return self.state["userId"]

    def available_devices(self):
        return self._call("/market/devices", method="GET").get("devices", [])

    def run_on(self, device_id, command, image=DEFAULT_IMAGE, gpu_index=None):
        if isinstance(command, str):
            command = ["sh", "-c", command]
        value = self._call("/jobs", data={"image": image, "command": command,
                                          "gpuIndex": gpu_index, "tier": None,
                                          "dependsOn": [], "deviceId": device_id})
        self.state.setdefault("jobs", []).append(value["jobId"])
        self.state["jobs"] = self.state["jobs"][-50:]
        private_json(self.path, self.state)
        return value

    def job(self, job_id):
        return self._call(f"/jobs/{job_id}", method="GET")

    def cancel(self, job_id):
        return self._call(f"/jobs/{job_id}/cancel")
