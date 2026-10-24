"""
Renewing the host's Codex login: near expiry agentd runs ``codex exec`` on the
host so it refreshes its own login, then reads it again. A stand-in ``codex``
here writes the refreshed login the way the real one would.
"""
import asyncio
import base64
import json
import time

import pytest

from agentd import model_proxy
from agentd.model_proxy import CodexChatGPTCredentials, CredentialError


def _jwt(exp):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{claims}.s"


def _login(home, token):
    (home / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "tokens": {"access_token": token, "account_id": "acct"}}))


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """A fake host ``codex`` that saves a login good for 10 days into $CODEX_HOME."""
    script = tmp_path / "codex"
    script.write_text(f"""#!/bin/sh
cat > "$CODEX_HOME/auth.json" <<EOF
{{"auth_mode": "chatgpt", "tokens": {{"access_token": "{_jwt(time.time() + 10 * 86400)}", "account_id": "acct"}}}}
EOF
echo "$@" > "$CODEX_HOME/argv"
""")
    script.chmod(0o755)
    monkeypatch.setattr(model_proxy, "host_codex", lambda: str(script))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(CodexChatGPTCredentials, "_renewing", {})
    monkeypatch.setattr(CodexChatGPTCredentials, "_renewed_at", {})
    return home


def test_an_expired_login_waits_for_the_cli_and_uses_what_it_saved(codex):
    _login(codex, _jwt(time.time() - 60))
    creds = CodexChatGPTCredentials(codex)

    async def main():
        headers = {}
        await creds.apply(headers)
        assert creds.renewals == 1
        assert headers["authorization"] == "Bearer " + json.loads((codex / "auth.json").read_text())["tokens"]["access_token"]
        assert (codex / "argv").read_text().split()[0] == "exec"
    asyncio.run(main())


def test_a_login_near_expiry_renews_in_the_background(codex):
    old = _jwt(time.time() + 3600)
    _login(codex, old)
    creds = CodexChatGPTCredentials(codex)

    async def main():
        headers = {}
        await creds.apply(headers)
        assert headers["authorization"] == f"Bearer {old}", "not waited for"
        await asyncio.wait_for(asyncio.shield(CodexChatGPTCredentials._renewing[creds.path]), 10)
        await creds.apply(headers)
        assert headers["authorization"] != f"Bearer {old}"
        assert creds.renewals == 1
    asyncio.run(main())


def test_an_expired_login_the_cli_could_not_renew_fails(codex, monkeypatch):
    monkeypatch.setattr(model_proxy, "host_codex", lambda: None)
    _login(codex, _jwt(time.time() - 60))
    creds = CodexChatGPTCredentials(codex)

    async def main():
        with pytest.raises(CredentialError, match="expired"):
            await creds.apply({})
        with pytest.raises(CredentialError, match="expired"):
            await creds.apply({})
        assert CodexChatGPTCredentials._renewed_at, "tried once; not again within RENEW_EVERY_S"
    asyncio.run(main())
