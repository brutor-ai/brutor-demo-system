# brutor-agent-auth wheels (optional)

The two agents depend on `brutor-agent-auth>=0.2.0,<0.3` (DPoP for the
screening agent, mutual TLS for the fraud screener). Their images install it
from PyPI. To build them with a wheel of your own instead (an SDK built from
its source, for example), put it here, or point `BRUTOR_AGENT_AUTH_WHEELS` (in
`.env`) at a directory that holds one:

```bash
python -m pip wheel --no-deps -w sdk-wheels <brutor-agent-control>/sdk/python/brutor-agent-auth
./demo.sh up
```

`docker-compose.yml` hands this directory to both image builds as the build
context `brutor-agent-auth-wheels`, and pip looks here before the package
index (`--find-links`); the version range in each agent's `pyproject.toml`
still applies. Wheels are not tracked (`.gitignore`).
