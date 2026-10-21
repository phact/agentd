"""
Renewing the host's Claude login: near expiry agentd runs the real ``claude``
CLI on the host so it renews its own login, then reads it again.
"""
import asyncio
import json
import sys
import time

import aiohttp
import pytest

from agentd.model_proxy import ANTHROPIC_API, ClaudeCodeCredentials, CredentialError, host_claude
from test.live import live

needs_claude = pytest.mark.skipif(host_claude() is None, reason="no claude CLI on the host")


@needs_claude
def test_an_expired_login_waits_for_the_cli_then_fails_if_it_did_not_renew(tmp_path, monkeypatch):
    # A config dir of its own: the CLI finds no login there, so it can't renew this one.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "tok-old", "expiresAt": (time.time() - 60) * 1000}}))
    creds = ClaudeCodeCredentials()

    async def main():
        with pytest.raises(CredentialError, match="expired"):
            await creds.apply({})
        assert creds.renewals == 1, "ran the CLI and waited for it"
        with pytest.raises(CredentialError, match="expired"):
            await creds.apply({})
        assert creds.renewals == 1, "not again within RENEW_EVERY_S"
    asyncio.run(main())


@live
@needs_claude
def test_renewal_runs_the_cli_and_rereads_the_login():
    """The login looks close to expiry (a margin longer than any token lives):
    requests go on with the current token while the CLI runs, and the token read
    afterwards works."""
    creds = ClaudeCodeCredentials()
    creds.REFRESH_MARGIN_S = 10 * 365 * 86400

    async def main():
        headers = {}
        await creds.apply(headers)
        assert headers["authorization"].startswith("Bearer ") and creds._renewing is not None, "not waited for"
        await asyncio.wait_for(asyncio.shield(creds._renewing), 150)
        assert creds.renewals == 1
        headers = {"anthropic-version": "2023-06-01"}
        await creds.apply(headers)
        assert creds.renewals == 1, "not again within RENEW_EVERY_S"
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{ANTHROPIC_API}/v1/models?limit=1", headers=headers) as r:
                assert r.status == 200, "the re-read login works"
    asyncio.run(main())
