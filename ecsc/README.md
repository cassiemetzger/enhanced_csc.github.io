# ECSC account portal

The ECSC account portal is integrated into the main Flask application in the repository root.
It is mounted at `/ecsc`; visitors can view the sky publicly, while source details, searches,
and data downloads require a signed-in account. New accounts require administrator approval.

See [INTEGRATION.md](../INTEGRATION.md) for setup, deployment, account-management commands,
and environment variables. The portal package lives here; install its dependencies with:

```bash
pip install -r ecsc/requirements.txt
```

The integrated site can also be containerized from the repository root with
`docker build -f ecsc/Dockerfile -t ecsc .`.

New deployments should use `ECSC_*` settings and `flask --app app ecsc ...` commands.
For compatibility, the previous `IMBH_*` and `PORTAL_*` settings, `imbh` CLI alias,
old `/imbh/...` links, and existing `data/imbh/` data directory continue to work.
