"""Credential probe: what eToro auth does this worker actually hold?

Read-only diagnostic added while chasing the 2026-12-11 401 incident: the
session poll gets 401 on every eToro route with the freshly rotated token #8,
so the question is whether the secret value the worker holds is corrupted
(bad paste, stray newline, truncation) or whether eToro rejects the token
itself. The probe answers both at once: it reports the credential's length
and SHA-256 (NEVER the value) plus the HTTP status and body snippet of one
read-only eToro call (pnl). No order is ever sent; run it manually only.
"""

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
    etoro_status: int | None = None
    etoro_body: str | None = None


@workflows.workflow.define(
    name="probe-credential",
    workflow_display_name="eToro agent: credential probe",
    workflow_description=(
        "Read-only diagnostic: length and SHA-256 of the eToro credential this "
        "worker holds (never the value itself) and the HTTP status of one "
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
        client = EtoroClient()
        status, data = await client.call("GET", routes(etoro_env.etoro_account)["pnl"])
        out.etoro_status = status
        if data is not None:
            out.etoro_body = str(data)[:200]
        return out
