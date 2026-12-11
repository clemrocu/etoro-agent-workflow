"""Credential probe: what eToro auth does this worker actually hold?

Read-only diagnostic added while chasing the 2026-12-11 401 incident: the
session poll gets 401 on every eToro route with the freshly rotated token #8,
so the question is whether the secret value the worker holds is corrupted
(bad paste, stray newline, truncation) or whether eToro rejects the token
itself. The probe answers both at once: the workflow body reports each bound
credential's length and SHA-256 (NEVER the value), and an activity makes
one read-only eToro call (pnl) to report the HTTP status. The untouched
ntfy_topic binding acts as the control group: it proves whether deployment
secret injection delivers real values at all. No order is ever sent; run it
manually only. Revision marker 2026-12-11b: force a fresh worker start to
re-resolve the latest secret version after a rotation.
"""

from datetime import timedelta

from mistralai import workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from env.etoro import env as etoro_env
    from worker.etoro import EtoroClient, routes


class ProbeResult(BaseModel):
    has_token: bool
    token_length: int | None = None
    token_sha256: str | None = None
    stripped_length: int | None = None
    stripped_sha256: str | None = None
    has_whitespace_padding: bool | None = None
    ntfy_length: int | None = None
    ntfy_sha256: str | None = None
    etoro_status: int | None = None
    etoro_body: str | None = None


@workflows.activity(start_to_close_timeout=timedelta(seconds=30))
async def probe_etoro_call() -> dict[str, object]:
    """One read-only eToro call (pnl) with the credential this worker holds."""
    client = EtoroClient()
    status, data = await client.call("GET", routes(etoro_env.etoro_account)["pnl"])
    return {"status": status, "body": str(data)[:200] if data is not None else None}


@workflows.workflow.define(
    name="probe-credential",
    workflow_display_name="eToro agent: credential probe",
    workflow_description=(
        "Read-only diagnostic: length and SHA-256 of the credentials this "
        "worker holds (never the values themselves) and the HTTP status of one "
        "read-only eToro call. No order is ever sent. Run manually only."
    ),
)
class ProbeCredential:
    @workflows.workflow.entrypoint
    async def run(self) -> ProbeResult:
        import hashlib

        raw = etoro_env.etoro_token or ""
        out = ProbeResult(has_token=bool(raw))
        if raw:
            stripped = raw.strip()
            out.token_length = len(raw)
            out.token_sha256 = hashlib.sha256(raw.encode()).hexdigest()
            out.stripped_length = len(stripped)
            out.stripped_sha256 = hashlib.sha256(stripped.encode()).hexdigest()
            out.has_whitespace_padding = len(raw) != len(stripped)
        topic = etoro_env.ntfy_topic or ""
        if topic:
            out.ntfy_length = len(topic)
            out.ntfy_sha256 = hashlib.sha256(topic.encode()).hexdigest()
        res = await probe_etoro_call()
        out.etoro_status = int(res["status"])
        body = res.get("body")
        out.etoro_body = str(body) if body is not None else None
        return out
