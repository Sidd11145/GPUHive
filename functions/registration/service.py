import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import uuid


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def utcnow():
    return datetime.now(timezone.utc)


def hash_secret(value):
    return hashlib.sha256(value.encode()).hexdigest()


def text(value, name, maximum=300):
    if not isinstance(value, str) or not 0 < len(value) <= maximum:
        raise ApiError(400, f"Invalid {name}")
    return value


def optional_text(value, name, maximum=300):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > maximum:
        raise ApiError(400, f"Invalid {name}")
    return value.strip()


def output_text(value, name, maximum):
    # Job output is kept byte-for-byte (no strip): trailing newlines matter to
    # children that consume it as input.
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > maximum:
        raise ApiError(400, f"Invalid {name}")
    return value


def validate_hardware(hardware):
    if not isinstance(hardware, dict):
        raise ApiError(400, "Hardware must be an object")
    try:
        encoded = json.dumps(hardware, allow_nan=False)
    except (ValueError, TypeError):
        raise ApiError(400, "Invalid hardware data") from None
    if len(encoded) > 32768:
        raise ApiError(400, "Hardware report exceeds 32 KiB")
    gpus = hardware.get("gpus")
    if not isinstance(gpus, list) or len(gpus) > 16:
        raise ApiError(400, "Hardware must contain at most 16 GPUs")
    for gpu in gpus:
        if not isinstance(gpu, dict):
            raise ApiError(400, "Invalid GPU report")
        text(gpu.get("name"), "GPU name")
        for field in ("vramTotalMiB", "vramFreeMiB"):
            value = gpu.get(field)
            if value is not None and (type(value) is not int or not 0 <= value <= 1048576):
                raise ApiError(400, f"Invalid {field}")
        total, free = gpu.get("vramTotalMiB"), gpu.get("vramFreeMiB")
        if total is not None and free is not None and free > total:
            raise ApiError(400, "Free VRAM cannot exceed total VRAM")
    if type(hardware.get("simulated", False)) is not bool:
        raise ApiError(400, "Invalid simulation flag")
    return json.loads(encoded)


@dataclass(frozen=True)
class Settings:
    token_ttl_seconds: int = 900
    heartbeat_interval_seconds: int = 300
    # While a device is listed as available for rent it polls faster, so a
    # renter's task starts within about a minute instead of a full heartbeat.
    # 60s keeps ~10 renting GPUs inside Firestore's free daily write quota.
    renting_heartbeat_seconds: int = 60
    offline_after_seconds: int = 900
    request_cooldown_seconds: int = 60
    approval_poll_interval_seconds: int = 30
    job_lease_seconds: int = 1800
    job_max_attempts: int = 3
    allowed_images: frozenset = frozenset()
    tier_a_mib: int = 4096
    tier_b_mib: int = 8192
    tier_c_mib: int = 12288

    def __post_init__(self):
        if not 0 < self.tier_a_mib < self.tier_b_mib < self.tier_c_mib:
            raise ValueError("Tier thresholds must increase")
        if self.token_ttl_seconds <= 0 or self.heartbeat_interval_seconds <= 0:
            raise ValueError("Token and heartbeat intervals must be positive")
        if not 10 <= self.renting_heartbeat_seconds <= self.heartbeat_interval_seconds:
            raise ValueError("Renting heartbeat must be between 10 seconds and the normal heartbeat")
        if self.offline_after_seconds < self.heartbeat_interval_seconds * 2:
            raise ValueError("Offline timeout must allow at least two heartbeats")
        if not 5 <= self.approval_poll_interval_seconds <= 300:
            raise ValueError("Approval polling interval must be between 5 and 300 seconds")
        if self.job_lease_seconds <= 0 or self.job_max_attempts < 1:
            raise ValueError("Job lease must be positive and allow at least one attempt")

    def tier(self, hardware):
        # A per-device summary based on its largest GPU, never summed VRAM.
        largest = max((g.get("vramTotalMiB") or 0 for g in hardware["gpus"]), default=0)
        for tier, threshold in (("C", self.tier_c_mib), ("B", self.tier_b_mib), ("A", self.tier_a_mib)):
            if largest >= threshold:
                return tier
        return None


class RegistrationService:
    def __init__(self, store, mailer, issuer_secret, settings=None, clock=utcnow):
        if len(issuer_secret) < 32:
            raise ValueError("Device issuer secret must contain at least 32 characters")
        self.store, self.mailer = store, mailer
        self.issuer_secret = issuer_secret.encode()
        self.settings = settings or Settings()
        self.clock = clock

    def request(self, email, name, availability=None, location=None):
        email = text(email, "email", 254).strip()
        if not re.fullmatch(r"[^\s@<>]{1,64}@[^\s@<>]+\.[^\s@<>]+", email):
            raise ApiError(400, "Enter a valid email address")
        name = text(name, "name", 120).strip()
        availability = optional_text(availability, "availability", 200)
        location = optional_text(location, "location", 120)
        now, token = self.clock(), f"{secrets.randbelow(10 ** 6):06d}"
        token_hash, limiter = hash_secret(token), hash_secret(email.casefold())
        expires = now + timedelta(seconds=self.settings.token_ttl_seconds)
        def create(tx):
            last = tx.get("registrationRequestLimits", limiter)
            if last and (now - last["lastRequestedAt"]).total_seconds() < self.settings.request_cooldown_seconds:
                raise ApiError(429, "Wait before requesting another registration code")
            tx.set("registrationTokens", token_hash, {
                "email": email, "name": name, "availability": availability, "location": location,
                "createdAt": now, "expiresAt": expires, "usedAt": None,
                "revoked": False, "emailStatus": "sending", "deviceId": None, "registrationNonceHash": None,
            })
            tx.set("registrationRequestLimits", limiter, {"lastRequestedAt": now, "tokenHash": token_hash})
        self.store.transaction(create)
        try:
            self.mailer.send_token(email, token, expires)
        except Exception:
            def failed(tx):
                doc = tx.get("registrationTokens", token_hash)
                last = tx.get("registrationRequestLimits", limiter)
                doc.update(revoked=True, emailStatus="failed")
                tx.set("registrationTokens", token_hash, doc)
                if last and last["tokenHash"] == token_hash:
                    last["lastRequestedAt"] = now - timedelta(seconds=self.settings.request_cooldown_seconds)
                    tx.set("registrationRequestLimits", limiter, last)
            self.store.transaction(failed)
            raise ApiError(502, "Email delivery failed; request a new code") from None
        self.store.transaction(lambda tx: tx.update("registrationTokens", token_hash, {"emailStatus": "sent"}))
        return {"status": "token_sent", "expiresAt": expires.isoformat()}

    @staticmethod
    def _id(value):
        try:
            return str(uuid.UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ApiError(400, "Invalid ID") from None

    @staticmethod
    def _nonce(value):
        value = text(value, "registration nonce", 256)
        if len(value) < 32:
            raise ApiError(400, "Registration nonce is too short")
        return value

    def register(self, token, device_id, nonce, hardware):
        token = text(token, "registration token", 256).strip()
        device_id, nonce = self._id(device_id), self._nonce(nonce)
        hardware = validate_hardware(hardware)
        token_hash, nonce_hash, now = hash_secret(token), hash_secret(nonce), self.clock()
        def enroll(tx):
            token_doc = tx.get("registrationTokens", token_hash)
            device = tx.get("devices", device_id)
            if token_doc is None or token_doc["revoked"]:
                raise ApiError(401, "Invalid registration token")
            if token_doc["emailStatus"] != "sent":
                raise ApiError(409, "Token email has not completed delivery")
            if token_doc["usedAt"] is not None:
                if (token_doc["deviceId"] == device_id and device
                        and hmac.compare_digest(token_doc["registrationNonceHash"], nonce_hash)
                        and hmac.compare_digest(device["registrationNonceHash"], nonce_hash)):
                    return device
                raise ApiError(409, "Registration token has already been used")
            if token_doc["expiresAt"] <= now:
                raise ApiError(401, "Registration token has expired")
            if device is not None:
                raise ApiError(409, "Device ID is already registered")
            device = {
                "email": token_doc["email"], "emailVerifiedAt": now,
                "name": token_doc.get("name", ""), "availability": token_doc.get("availability", ""),
                "location": token_doc.get("location", ""),
                "hardware": hardware, "suggestedTier": self.settings.tier(hardware),
                "hardwareVerification": "self_reported", "speedScore": None,
                "status": "pending_approval", "registrationNonceHash": nonce_hash,
                "credentialHash": None, "credentialSalt": None, "enabled": False,
                "registeredAt": now, "reviewedAt": None, "lastSeenAt": None, "telemetry": {},
            }
            token_doc.update(usedAt=now, deviceId=device_id, registrationNonceHash=nonce_hash)
            tx.set("devices", device_id, device)
            tx.set("registrationTokens", token_hash, token_doc)
            return device
        device = self.store.transaction(enroll)
        return {"deviceId": device_id, "status": device["status"],
                "approvalPollIntervalSeconds": self.settings.approval_poll_interval_seconds}

    def enroll_direct(self, name, email, availability, location, device_id, nonce, hardware):
        # Simple no-OTP, no-approval path: create the device already approved and
        # enabled, returning its credential so it can heartbeat immediately.
        name = text(name, "name", 120).strip()
        email = optional_text(email, "email", 254)
        if email and not re.fullmatch(r"[^\s@<>]{1,64}@[^\s@<>]+\.[^\s@<>]+", email):
            raise ApiError(400, "Enter a valid email address")
        availability = optional_text(availability, "availability", 200)
        location = optional_text(location, "location", 120)
        device_id, nonce = self._id(device_id), self._nonce(nonce)
        hardware = validate_hardware(hardware)
        nonce_hash, now = hash_secret(nonce), self.clock()
        salt = secrets.token_urlsafe(32)
        def enroll(tx):
            existing = tx.get("devices", device_id)
            if existing is not None:
                if hmac.compare_digest(existing["registrationNonceHash"], nonce_hash):
                    return existing
                raise ApiError(409, "Device ID is already registered")
            device = {
                "email": email, "emailVerifiedAt": None,
                "name": name, "availability": availability, "location": location,
                "hardware": hardware, "suggestedTier": self.settings.tier(hardware),
                "hardwareVerification": "self_reported", "speedScore": None,
                "status": "approved", "registrationNonceHash": nonce_hash,
                "credentialHash": None, "credentialSalt": salt, "enabled": True,
                "available": True,
                "registeredAt": now, "reviewedAt": now, "lastSeenAt": None, "telemetry": {},
            }
            device["credentialHash"] = hash_secret(self._credential(device_id, device))
            tx.set("devices", device_id, device)
            return device
        device = self.store.transaction(enroll)
        credential = self._credential(device_id, device)
        return {"deviceId": device_id, "status": device["status"],
                "credential": credential,
                "heartbeatIntervalSeconds": self._heartbeat_for(device)}

    @staticmethod
    def _is_available(device):
        # Devices from the older approval flow have no flag and keep working.
        return device.get("available", True) is not False

    def _heartbeat_for(self, device):
        if self._is_available(device):
            return self.settings.renting_heartbeat_seconds
        return self.settings.heartbeat_interval_seconds

    def _online(self, device, now):
        seen = device.get("lastSeenAt")
        return bool(device.get("status") == "approved" and device.get("enabled") and seen
                    and (now - seen).total_seconds() < self.settings.offline_after_seconds)

    def _rentable(self, device, now):
        # Listed only while renting AND heartbeating recently. A closed app drops
        # off the list within about a minute, not the 15-minute offline window.
        seen = device.get("lastSeenAt")
        window = self.settings.renting_heartbeat_seconds * 4
        return bool(self._online(device, now) and self._is_available(device)
                    and (now - seen).total_seconds() < window)

    def set_available(self, device_id, credential, available):
        # The donor's Rent / Stop renting switch. Stopping only hides the device
        # and stops new claims; a job already running finishes normally.
        device_id = self._id(device_id)
        credential = text(credential, "device credential", 256)
        if type(available) is not bool:
            raise ApiError(400, "available must be true or false")
        def update(tx):
            device = self._authenticate_device(tx, device_id, credential)
            now = self.clock()
            tx.update("devices", device_id, {"available": available, "lastSeenAt": now})
            device.update(available=available, lastSeenAt=now)
            return device
        device = self.store.transaction(update)
        return {"deviceId": device_id, "available": available,
                "heartbeatIntervalSeconds": self._heartbeat_for(device)}

    def available_devices(self):
        # The public "Available GPUs" list. Only what a renter needs to choose:
        # never email, credentials, or the raw hardware report.
        now, result = self.clock(), []
        busy = {job.get("deviceId") for _, job in self.store.list("jobs", "status", "assigned")}
        queued = {}
        for _, job in self.store.list("jobs", "status", "pending"):
            if job.get("targetDeviceId"):
                queued[job["targetDeviceId"]] = queued.get(job["targetDeviceId"], 0) + 1
        for key, doc in self.store.list("devices", "status", "approved"):
            if not self._rentable(doc, now):
                continue
            gpus = [{"name": g.get("name"), "vramTotalMiB": g.get("vramTotalMiB")}
                    for g in (doc.get("hardware") or {}).get("gpus", [])]
            result.append({"deviceId": key, "name": doc.get("name", ""),
                           "location": doc.get("location", ""), "gpus": gpus,
                           "tier": doc.get("suggestedTier"),
                           "busy": key in busy, "queuedJobs": queued.get(key, 0),
                           "lastSeenAt": doc.get("lastSeenAt")})
        return result

    def _credential(self, device_id, device):
        message = json.dumps(["gridgpu-device-v2", device_id, device["registrationNonceHash"],
                              device["credentialSalt"]], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(hmac.digest(self.issuer_secret, message, "sha256")).decode().rstrip("=")

    def review(self, device_id, approve):
        device_id, now = self._id(device_id), self.clock()
        target, salt = ("approved", secrets.token_urlsafe(32)) if approve else ("rejected", None)
        def review(tx):
            device = tx.get("devices", device_id)
            if device is None:
                raise ApiError(404, "Unknown device")
            if device["status"] == target:
                return
            if device["status"] != "pending_approval":
                raise ApiError(409, "Device has already been reviewed")
            device.update(status=target, reviewedAt=now, enabled=approve)
            if approve:
                device["credentialSalt"] = salt
                device["credentialHash"] = hash_secret(self._credential(device_id, device))
            tx.set("devices", device_id, device)
        self.store.transaction(review)
        return {"deviceId": device_id, "status": target}

    def approval_status(self, device_id, nonce):
        device_id, nonce = self._id(device_id), self._nonce(nonce)
        device = self.store.transaction(lambda tx: tx.get("devices", device_id))
        if device is None or not hmac.compare_digest(device["registrationNonceHash"], hash_secret(nonce)):
            raise ApiError(401, "Invalid installation identity")
        result = {"deviceId": device_id, "status": device["status"], "enabled": device["enabled"],
                  "approvalPollIntervalSeconds": self.settings.approval_poll_interval_seconds}
        if device["status"] == "approved" and device["enabled"]:
            credential = self._credential(device_id, device)
            if not device["credentialHash"] or not hmac.compare_digest(device["credentialHash"], hash_secret(credential)):
                raise ApiError(503, "Device credential unavailable; contact the owner")
            result.update(credential=credential, heartbeatIntervalSeconds=self.settings.heartbeat_interval_seconds)
        return result

    def heartbeat(self, device_id, credential, telemetry):
        device_id = self._id(device_id)
        credential = text(credential, "device credential", 256)
        if not isinstance(telemetry, dict) or set(telemetry) - {"gpus", "busy"}:
            raise ApiError(400, "Unsupported telemetry fields")
        telemetry = dict(telemetry)
        if "gpus" in telemetry:
            validate_hardware({"gpus": telemetry["gpus"]})
        if "busy" in telemetry and type(telemetry["busy"]) is not bool:
            raise ApiError(400, "Invalid busy flag")
        now = self.clock()
        def update(tx):
            device = self._authenticate_device(tx, device_id, credential)
            tx.update("devices", device_id, {"lastSeenAt": now, "telemetry": telemetry})
            return device
        device = self.store.transaction(update)
        return {"deviceId": device_id, "lastSeenAt": now.isoformat(),
                "available": self._is_available(device),
                "heartbeatIntervalSeconds": self._heartbeat_for(device),
                "jobsWaiting": self._waiting_for(device_id, device)}

    @staticmethod
    def _claimable(job, device_id, device_tier):
        target = job.get("targetDeviceId")
        if target:
            return target == device_id
        return not job.get("tier") or job["tier"] == device_tier

    def _waiting_for(self, device_id, device):
        # How many pending jobs this device could claim right now, so an idle
        # donor can claim immediately instead of waiting a full heartbeat cycle.
        if not self._is_available(device):
            return 0
        return sum(1 for _, job in self.store.list("jobs", "status", "pending")
                   if self._claimable(job, device_id, device.get("suggestedTier")))

    def _authenticate_device(self, tx, device_id, credential):
        device = tx.get("devices", device_id)
        if (device is None or device.get("status") != "approved" or not device.get("credentialHash")
                or not hmac.compare_digest(device["credentialHash"], hash_secret(credential))):
            raise ApiError(401, "An approved device credential is required")
        if not device["enabled"]:
            raise ApiError(403, "Device is disabled")
        return device

    def enroll_user(self, email, name):
        # Open self-signup: anyone with a valid email gets a submitter account and
        # credential immediately. An `approved` flag is stored so owner-gated
        # signup can be switched on later without a schema change.
        # Email is optional so the desktop app can create a renter account
        # silently the first time someone opens the Available GPUs tab.
        email = optional_text(email, "email", 254)
        if email and not re.fullmatch(r"[^\s@<>]{1,64}@[^\s@<>]+\.[^\s@<>]+", email):
            raise ApiError(400, "Enter a valid email address")
        name = text(name, "name", 120).strip()
        user_id, now = str(uuid.uuid4()), self.clock()
        salt = secrets.token_urlsafe(32)
        def create(tx):
            user = {
                "email": email, "name": name, "approved": True,
                "credentialHash": None, "credentialSalt": salt, "createdAt": now,
            }
            user["credentialHash"] = hash_secret(self._user_credential(user_id, user))
            tx.set("users", user_id, user)
            return user
        user = self.store.transaction(create)
        return {"userId": user_id, "credential": self._user_credential(user_id, user)}

    def _user_credential(self, user_id, user):
        message = json.dumps(["gridgpu-user-v1", user_id, user["credentialSalt"]],
                             separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(hmac.digest(self.issuer_secret, message, "sha256")).decode().rstrip("=")

    def _authenticate_user(self, tx, user_id, credential):
        user = tx.get("users", user_id)
        if (user is None or not user.get("credentialHash")
                or not hmac.compare_digest(user["credentialHash"], hash_secret(credential))):
            raise ApiError(401, "A valid user credential is required")
        if not user.get("approved"):
            raise ApiError(403, "User account is not approved")
        return user

    def authenticate_user(self, user_id, credential):
        user_id = self._id(user_id)
        credential = text(credential, "user credential", 256)
        self.store.transaction(lambda tx: self._authenticate_user(tx, user_id, credential))
        return user_id

    def submit_job_as_user(self, user_id, credential, image, command, gpu_index=None,
                           tier=None, depends_on=None, device_id=None):
        user_id = self._id(user_id)
        credential = text(credential, "user credential", 256)
        self.store.transaction(lambda tx: self._authenticate_user(tx, user_id, credential))
        return self.submit_job(image, command, gpu_index, tier, depends_on,
                               owner_user_id=user_id, device_id=device_id)

    def submit_job(self, image, command, gpu_index=None, tier=None, depends_on=None,
                   owner_user_id=None, device_id=None):
        image = self._allowed_image(image)
        if isinstance(command, str):
            command = [command]
        if not isinstance(command, list) or not command or len(command) > 64:
            raise ApiError(400, "Command must be a non-empty list of up to 64 arguments")
        command = [text(arg, "command argument", 1024) for arg in command]
        if gpu_index is not None and (type(gpu_index) is not int or not 0 <= gpu_index <= 63):
            raise ApiError(400, "Invalid GPU index")
        if tier is not None and tier not in ("A", "B", "C"):
            raise ApiError(400, "Invalid tier")
        depends_on = self._parents(depends_on)
        if device_id is not None:
            device_id = self._id(device_id)
        job_id, now = str(uuid.uuid4()), self.clock()
        def create(tx):
            if device_id is not None:
                # Renter picked a GPU from the Available list: it must still be
                # renting and online, and only that device may claim the job.
                device = tx.get("devices", device_id)
                if device is None or not self._rentable(device, now):
                    raise ApiError(409, "That GPU is no longer available")
            # Parents must already exist. A job references only prior job IDs, so
            # the dependency graph is forward-only and can never contain a cycle.
            inputs, waiting = {}, False
            for parent_id in depends_on:
                parent = tx.get("jobs", parent_id)
                if parent is None:
                    raise ApiError(400, "Unknown dependency job")
                # A user may only chain off their own jobs; otherwise a parent's
                # output would leak into another user's job via inputs.
                if parent.get("ownerUserId") != owner_user_id:
                    raise ApiError(403, "Cannot depend on another owner's job")
                if parent["status"] == "failed":
                    raise ApiError(409, "A dependency has already failed")
                if parent["status"] == "completed":
                    inputs[parent_id] = parent["stdout"]
                else:
                    waiting = True
            status = "blocked" if waiting else "pending"
            tx.set("jobs", job_id, {
                "image": image, "command": command, "gpuIndex": gpu_index, "tier": tier,
                "dependsOn": depends_on, "inputs": inputs, "ownerUserId": owner_user_id,
                "targetDeviceId": device_id,
                "status": status, "deviceId": None, "createdAt": now, "assignedAt": None,
                "leaseExpiresAt": None, "attempts": 0,
                "finishedAt": None, "stdout": None, "stderr": None, "exitCode": None, "gpuCheck": None,
            })
            return status
        status = self.store.transaction(create)
        return {"jobId": job_id, "status": status}

    def _allowed_image(self, image):
        image = text(image, "image", 200).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}", image):
            raise ApiError(400, "Invalid container image reference")
        allowed = self.settings.allowed_images
        if allowed and image not in allowed:
            raise ApiError(403, "Container image is not in the allow-list")
        return image

    @staticmethod
    def _parents(depends_on):
        if depends_on is None:
            return []
        if not isinstance(depends_on, list) or len(depends_on) > 64:
            raise ApiError(400, "dependsOn must be a list of up to 64 job IDs")
        parents = [RegistrationService._id(value) for value in depends_on]
        if len(set(parents)) != len(parents):
            raise ApiError(400, "Duplicate dependency job ID")
        return parents

    def claim_job(self, device_id, credential):
        device_id = self._id(device_id)
        credential = text(credential, "device credential", 256)
        # Reclaim abandoned jobs in their own transaction first, so the claim
        # scan below (which reads committed state) can see any requeued jobs.
        self.store.transaction(lambda tx: self._reclaim_stale(tx, self.clock()))
        def claim(tx):
            device = self._authenticate_device(tx, device_id, credential)
            if not self._is_available(device):
                return {}
            now = self.clock()
            device_tier = device.get("suggestedTier")
            for key, job in self.store.list("jobs", "status", "pending"):
                if not self._claimable(job, device_id, device_tier):
                    continue
                fresh = tx.get("jobs", key)
                if fresh is None or fresh["status"] != "pending":
                    continue
                lease = now + timedelta(seconds=self.settings.job_lease_seconds)
                fresh.update(status="assigned", deviceId=device_id, assignedAt=now,
                             leaseExpiresAt=lease, attempts=fresh.get("attempts", 0) + 1)
                tx.set("jobs", key, fresh)
                return {"jobId": key, "image": fresh["image"],
                        "command": fresh["command"], "gpuIndex": fresh["gpuIndex"],
                        "inputs": fresh.get("inputs", {}),
                        "leaseSeconds": self.settings.job_lease_seconds}
            return {}
        return self.store.transaction(claim)

    def _reclaim_stale(self, tx, now):
        # A donor that dies mid-job leaves its job stuck in 'assigned'. Once the
        # lease expires, reclaim it: requeue to 'pending' if attempts remain,
        # otherwise fail it and propagate failure to dependents. Runs lazily on
        # every claim, so no background sweeper is needed on serverless.
        for key, _ in self.store.list("jobs", "status", "assigned"):
            job = tx.get("jobs", key)
            if job is None or job["status"] != "assigned":
                continue
            lease = job.get("leaseExpiresAt")
            if lease is None or lease > now:
                continue
            if job.get("attempts", 0) < self.settings.job_max_attempts:
                job.update(status="pending", deviceId=None, assignedAt=None, leaseExpiresAt=None)
                tx.set("jobs", key, job)
            else:
                job.update(status="failed", finishedAt=now, exitCode=124,
                           stderr="job abandoned after exhausting attempts")
                tx.set("jobs", key, job)
                self._settle_dependents(tx, key, False, None, now)

    def report_job(self, device_id, credential, job_id, stdout, stderr, exit_code, gpu_check):
        device_id, job_id = self._id(device_id), self._id(job_id)
        credential = text(credential, "device credential", 256)
        if type(exit_code) is not int or not -256 <= exit_code <= 256:
            raise ApiError(400, "Invalid exit code")
        stdout = output_text(stdout, "stdout", 16384)
        stderr = output_text(stderr, "stderr", 16384)
        gpu_check = optional_text(gpu_check, "gpuCheck", 8192)
        now = self.clock()
        def finish(tx):
            self._authenticate_device(tx, device_id, credential)
            job = tx.get("jobs", job_id)
            if job is None or job.get("deviceId") != device_id:
                raise ApiError(404, "Unknown job for this device")
            if job["status"] != "assigned":
                raise ApiError(409, "Job is not awaiting a result")
            completed = exit_code == 0
            job.update(status="completed" if completed else "failed",
                       stdout=stdout, stderr=stderr, exitCode=exit_code,
                       gpuCheck=gpu_check, finishedAt=now, leaseExpiresAt=None)
            tx.set("jobs", job_id, job)
            self._settle_dependents(tx, job_id, completed, stdout, now)
        self.store.transaction(finish)
        return {"jobId": job_id, "status": "completed" if exit_code == 0 else "failed"}

    def _settle_dependents(self, tx, parent_id, parent_completed, parent_stdout, now):
        # A parent just finished. Blocked children that depend on it either become
        # runnable (all parents completed, inputs gathered) or fail (parent failed).
        for key, _ in self.store.list("jobs", "status", "blocked"):
            child = tx.get("jobs", key)
            if child is None or child["status"] != "blocked" or parent_id not in child.get("dependsOn", []):
                continue
            if not parent_completed:
                child.update(status="failed", finishedAt=now,
                             stderr=f"dependency {parent_id} failed", exitCode=1)
                tx.set("jobs", key, child)
                continue
            inputs, ready = dict(child.get("inputs", {})), True
            for dep_id in child["dependsOn"]:
                dep = tx.get("jobs", dep_id)
                if dep is None or dep["status"] != "completed":
                    ready = False
                    break
                inputs[dep_id] = dep["stdout"]
            child["inputs"] = inputs
            if ready:
                child["status"] = "pending"
            tx.set("jobs", key, child)

    def job_status(self, job_id):
        job_id = self._id(job_id)
        job = self.store.transaction(lambda tx: tx.get("jobs", job_id))
        if job is None:
            raise ApiError(404, "Unknown job")
        return {"jobId": job_id, **job}

    def user_job_status(self, user_id, credential, job_id):
        user_id, job_id = self._id(user_id), self._id(job_id)
        credential = text(credential, "user credential", 256)
        def read(tx):
            self._authenticate_user(tx, user_id, credential)
            job = tx.get("jobs", job_id)
            # A user may only see their own job; a mismatched owner is a 404, not
            # a 403, so job existence isn't leaked across users.
            if job is None or job.get("ownerUserId") != user_id:
                raise ApiError(404, "Unknown job")
            return job
        job = self.store.transaction(read)
        return {"jobId": job_id, **job, "queue": self.queue_overview()}

    def user_cancel_job(self, user_id, credential, job_id):
        user_id, job_id = self._id(user_id), self._id(job_id)
        credential = text(credential, "user credential", 256)
        now = self.clock()
        def cancel(tx):
            self._authenticate_user(tx, user_id, credential)
            job = tx.get("jobs", job_id)
            if job is None or job.get("ownerUserId") != user_id:
                raise ApiError(404, "Unknown job")
            # Only jobs not yet running (or finished) can be cancelled; an
            # assigned job is left to its lease to avoid racing a live donor.
            if job["status"] not in ("pending", "blocked"):
                raise ApiError(409, "Only a pending or blocked job can be cancelled")
            job.update(status="failed", finishedAt=now, exitCode=130,
                       stderr="cancelled by user")
            tx.set("jobs", job_id, job)
            self._settle_dependents(tx, job_id, False, None, now)
            return job["status"]
        self.store.transaction(cancel)
        return {"jobId": job_id, "status": "failed"}

    def devices(self, status=None):
        if status is not None and status not in ("pending_approval", "approved", "rejected"):
            raise ApiError(400, "Invalid device status")
        now, result = self.clock(), []
        private = {"credentialHash", "credentialSalt", "registrationNonceHash"}
        for key, doc in self.store.list("devices", "status" if status else None, status):
            public = {k: v for k, v in doc.items() if k not in private}
            seen = doc["lastSeenAt"]
            public["online"] = bool(doc["status"] == "approved" and doc["enabled"] and seen and
                (now - seen).total_seconds() < self.settings.offline_after_seconds)
            result.append({"deviceId": key, **public})
        return result

    def _online_donor_count(self, now):
        return sum(1 for _, doc in self.store.list("devices") if self._online(doc, now))

    def queue_overview(self):
        now = self.clock()
        pending = len(self.store.list("jobs", "status", "pending"))
        blocked = len(self.store.list("jobs", "status", "blocked"))
        return {"onlineDonors": self._online_donor_count(now),
                "pendingJobs": pending, "blockedJobs": blocked}

    def set_enabled(self, device_id, enabled):
        device_id = self._id(device_id)
        def update(tx):
            device = tx.get("devices", device_id)
            if device is None:
                raise ApiError(404, "Unknown device")
            if enabled and device["status"] != "approved":
                raise ApiError(409, "Approve the pending device before enabling it")
            tx.update("devices", device_id, {"enabled": enabled})
        self.store.transaction(update)
        return {"deviceId": device_id, "enabled": enabled}
