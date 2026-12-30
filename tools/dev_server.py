"""Run the GPUHive backend on this computer for trying the Rent / Available GPUs flow.

No Firebase, no email: an in-memory store that is wiped when you stop it.

    python tools/dev_server.py            # serves http://127.0.0.1:8080

Then open the app (python -m gridgpu) and put http://127.0.0.1:8080 in the
Server box. Open it on a second account/state dir to act as the renter:

    python -m gridgpu --gui --state-dir /tmp/renter
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "functions"))

from registration.api import create_app
from registration.service import RegistrationService
from registration.store import MemoryStore


class NoMail:
    def send_token(self, recipient, token, expires_at):
        print(f"[dev] would email code {token} to {recipient}")


if __name__ == "__main__":
    service = RegistrationService(MemoryStore(), NoMail(), "dev-issuer-secret-" * 3)
    create_app(service, "dev-admin-secret-" * 3).run(host="127.0.0.1", port=8080)
