# Optional local search with SocratiCode

Cipher uses `read`, `grep` and `glob` without any extra setup. To search an existing
SocratiCode snapshot, opt in for one local workspace. The connector stays off in
MicroVM sessions.

## Check the existing installation

- Use a trusted, preinstalled [SocratiCode 1.16.2](https://github.com/giancarloerra/SocratiCode/tree/v1.16.2)
  and Node.js outside the selected workspace. Cipher checks the installed package
  version before launching the server. Each approved request starts a fresh process.
- Keep [Qdrant](https://api.qdrant.tech/api-reference/points/get-point) running on
  `127.0.0.1:6333` with a completed index for the exact resolved project path.
  The connector supports the default collection prefix, path identity and index
  settings. It rejects linked projects, shared identities and unverified profiles.
- Keep the matching embedding model loaded in a trusted LM Studio server at
  `http://127.0.0.1:1234/v1`. Use local services that do not forward requests elsewhere.
  This connector supports local services without API keys. The existing index must
  use the same LM Studio model and vector dimensions.
- Use `SOCRATICODE_WATCHER=off` and `SOCRATICODE_AUTO_RESUME=off` in every other
  SocratiCode process that uses this checkout. Keep the snapshot unchanged during
  a search. Refresh it separately when you need newer files.

## Enable search for a session

Run from the Cipher checkout. Substitute the actual installed paths, model ID and
dimensions. Use the resolved absolute project directory, with no trailing slash.
Set these variables in the launching shell. Cipher ignores them in project `.env` files.

```sh
export CIPHER_SOCRATICODE_ROOT=/absolute/path/to/project
export CIPHER_SOCRATICODE_NODE=/absolute/path/to/node
export CIPHER_SOCRATICODE_SERVER=/absolute/path/to/socraticode/dist/index.js
export CIPHER_SOCRATICODE_MODEL=nomic-embed-text-v1.5
export CIPHER_SOCRATICODE_DIMENSIONS=768
./start.sh --execution local --workspace "$CIPHER_SOCRATICODE_ROOT"
```

Ask Cipher to check `codebase_status`, then ask it to use `codebase_search` for
a phrase such as “where are tool approvals handled”. Review the executable paths,
project and query before approving. Denying the request starts no process.

## What gets sent

The local server receives the workspace path. Cipher reads the stored project
metadata from Qdrant and checks the [index profile](https://github.com/giancarloerra/SocratiCode/blob/v1.16.2/src/services/index-profile.ts).
For a search, LM Studio receives the query and any embedding prefix. Qdrant receives
the search text and embedding. Cipher sends up to five hits to the configured
coding model as tool results, using at most 20 lines per hit from files whose
current contents match the stored hashes.

Cipher never asks SocratiCode to install anything, provision Docker, build an index
or start a watcher. A missing or incompatible snapshot, an unavailable service, a
changed hit or a timeout leaves the ordinary file tools available. A snapshot can
miss newly added files even when every returned hit is current.

## Disable search

Run `unset CIPHER_SOCRATICODE_ROOT` and restart Cipher. This leaves your services
and index unchanged.

## Check without local services

Run `uv run --locked python -m unittest discover -s backend/tests -p 'test_socraticode*.py'`.
The tests use a disposable MCP process and local fixtures. They exercise the
approval boundary, identity checks, snapshot policy, rejected queries and fallback.
