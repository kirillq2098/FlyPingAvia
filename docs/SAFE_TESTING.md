# Safe automated testing (Windows)

Never run pytest in the production checkout (`C:\AKULA\Flyping\app`).
Use a separate checkout named `testing`, without the production .env, database,
credentials or local configuration overrides. Use a separate virtual environment
and install the development dependencies (including pytest-socket 0.8.1).
Match production dependency versions before validating a release.

From the testing checkout:

```powershell
.\scripts\run-tests-safe.ps1
```

The launcher rejects a checkout not named testing, a present .env and inherited
pytest options that may alter plugin loading. The pytest configuration requires
pytest-socket, allows localhost connections for Windows asyncio, and adds the
checkout to the Python import path. The conftest checks inherited application
configuration, and the application DB module restricts pytest connections to
temporary SQLite files.

These are safeguards against accidental misuse, not an OS security boundary.
Do not pass options that override the safeguards. Do not copy production
credentials or databases to testing. For stronger protection, run tests under
a dedicated non-admin Windows account without access to the production data,
and restrict network access at OS level. Localhost is not isolated by the
pytest-socket settings, and subprocesses are not covered by its Python hooks.

After testing, verify production user counts and database integrity in read-only
mode. Review skipped tests and all failures before deploying. Apply only
reviewed code changes; do not copy the testing virtual environment or data
back to production.
