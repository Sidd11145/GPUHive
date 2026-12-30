from datetime import datetime
import hmac
import json
from pathlib import Path
import secrets

from flask import Flask, Response, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .service import ApiError


def create_app(service, admin_secret):
    if len(admin_secret) < 32:
        raise ValueError("Admin secret must contain at least 32 characters")
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

    def response(value, status=200):
        return Response(json.dumps(value, default=lambda v: v.isoformat() if isinstance(v, datetime) else str(v)),
                        status=status, content_type="application/json")

    def body(fields, optional=()):
        value = request.get_json()
        if (not isinstance(value, dict) or not set(fields) <= set(value)
                or set(value) - set(fields) - set(optional)):
            raise ApiError(400, "Request fields must be: " + ", ".join(fields))
        return value

    def user_bearer():
        parts = bearer().split(":", 1)
        if len(parts) != 2:
            raise ApiError(401, "Use Authorization: Bearer <userId>:<credential>")
        return parts

    def bearer():
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or len(header) > 512:
            raise ApiError(401, "Missing credential")
        return header[7:]

    @app.before_request
    def protect_admin():
        if request.path.startswith("/admin/"):
            if not hmac.compare_digest(bearer().encode(), admin_secret.encode()):
                raise ApiError(401, "Invalid admin credential")

    @app.after_request
    def private_response(result):
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Referrer-Policy"] = "no-referrer"
        return result

    @app.errorhandler(ApiError)
    def api_error(error):
        return response({"error": str(error)}, error.status)

    @app.errorhandler(BadRequest)
    def invalid_json(error):
        return response({"error": "Invalid JSON request"}, 400)

    @app.errorhandler(UnsupportedMediaType)
    def invalid_content_type(error):
        return response({"error": "Use application/json"}, 415)

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(error):
        return response({"error": "Request exceeds 64 KiB"}, 413)

    def page(name):
        nonce = secrets.token_urlsafe(16)
        html = (Path(__file__).parent / "pages" / name).read_text().replace("{{NONCE}}", nonce)
        result = Response(html, content_type="text/html")
        result.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        return result

    @app.get("/admin")
    def admin_page():
        # Public shell contains no data. Every data/action endpoint requires the owner's secret.
        return page("admin.html")

    @app.get("/health")
    def health():
        return response({"status": "ok"})

    @app.post("/requests")
    def new_request():
        data = body(["email", "name", "availability", "location"])
        return response(service.request(data["email"], data["name"],
                                        data["availability"], data["location"]), 202)

    @app.post("/users/enroll")
    def enroll_user():
        data = body(["email", "name"])
        return response(service.enroll_user(data["email"], data["name"]), 201)

    @app.get("/market/devices")
    def available_devices():
        # Any signed-in renter can browse; the list never includes emails or secrets.
        user_id, credential = user_bearer()
        service.authenticate_user(user_id, credential)
        return response({"devices": service.available_devices()})

    @app.post("/jobs")
    def submit_user_job():
        user_id, credential = user_bearer()
        # deviceId is optional: set it to run on a GPU picked from /market/devices.
        data = body(["image", "command", "gpuIndex", "tier", "dependsOn"], optional=["deviceId"])
        return response(service.submit_job_as_user(
            user_id, credential, data["image"], data["command"],
            data["gpuIndex"], data["tier"], data["dependsOn"], data.get("deviceId")), 201)

    @app.get("/jobs/<job_id>")
    def user_job_status(job_id):
        parts = user_bearer()
        return response(service.user_job_status(parts[0], parts[1], job_id))

    @app.post("/jobs/<job_id>/cancel")
    def user_cancel_job(job_id):
        parts = user_bearer()
        return response(service.user_cancel_job(parts[0], parts[1], job_id))

    @app.post("/admin/jobs")
    def submit_job():
        data = body(["image", "command", "gpuIndex", "tier", "dependsOn"])
        return response(service.submit_job(data["image"], data["command"],
                                           data["gpuIndex"], data["tier"],
                                           data["dependsOn"]), 201)

    @app.get("/admin/jobs/<job_id>")
    def job_status(job_id):
        return response(service.job_status(job_id))

    @app.post("/devices/<device_id>/jobs/claim")
    def claim_job(device_id):
        return response(service.claim_job(device_id, bearer()))

    @app.post("/devices/<device_id>/jobs/<job_id>/report")
    def report_job(device_id, job_id):
        data = body(["stdout", "stderr", "exitCode", "gpuCheck"])
        return response(service.report_job(device_id, bearer(), job_id,
                                           data["stdout"], data["stderr"],
                                           data["exitCode"], data["gpuCheck"]))

    @app.post("/admin/devices/<device_id>/approve")
    def approve(device_id):
        return response(service.review(device_id, True))

    @app.post("/admin/devices/<device_id>/reject")
    def reject(device_id):
        return response(service.review(device_id, False))

    @app.get("/admin/devices")
    def devices():
        return response(service.devices(request.args.get("status")))

    @app.post("/admin/devices/<device_id>/disable")
    def disable(device_id):
        return response(service.set_enabled(device_id, False))

    @app.post("/admin/devices/<device_id>/enable")
    def enable(device_id):
        return response(service.set_enabled(device_id, True))

    @app.post("/devices/register")
    def register():
        data = body(["token", "deviceId", "registrationNonce", "hardware"])
        return response(service.register(data["token"], data["deviceId"], data["registrationNonce"], data["hardware"]), 201)

    @app.post("/devices/enroll")
    def enroll():
        data = body(["name", "email", "availability", "location", "deviceId", "registrationNonce", "hardware"])
        return response(service.enroll_direct(
            data["name"], data["email"], data["availability"], data["location"],
            data["deviceId"], data["registrationNonce"], data["hardware"]), 201)

    @app.get("/devices/<device_id>/approval")
    def approval_status(device_id):
        return response(service.approval_status(device_id, bearer()))

    @app.post("/devices/<device_id>/availability")
    def availability(device_id):
        data = body(["available"])
        return response(service.set_available(device_id, bearer(), data["available"]))

    @app.post("/devices/<device_id>/heartbeat")
    def heartbeat(device_id):
        data = body(["telemetry"])
        return response(service.heartbeat(device_id, bearer(), data["telemetry"]))

    return app
