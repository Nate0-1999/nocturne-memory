# osimos-memory

`osimos-memory` is Osimos's Memory Palace service and migration package. It
is released in lockstep as a dependency of the public `osimos-harness`
distribution.

The service owns the extraction consent boundary at `/v1/extractions` and
`/v1/approval-queue`. Pending units use the internal `candidate` lifecycle
state and are excluded from ordinary memory listing, search, and injection.
Queue decisions are append-only; approval enacts the proposed verdict through
revisioned head changes and typed lineage edges, while denial revision-
tombstones the candidate as rejected.

Injection treats memory room as a versioned share of the active model context
window. The share is a ceiling, not a quota: unused room remains available to
conversation, while pinned memories always inject and report any overflow in
the prepare allocation. Share and threshold join the ordinary replay learner
after 100 authentic, hygiene-filtered owner dispositions; every learned
generation remains proposed until the owner activates it.

New users should start at the [Osimos quickstart](https://github.com/Nate0-1999/osimos-harness#local-quickstart)
and install `osimos-harness`; they do not need to install this package separately.

### Codex and Claude Code hooks

Installing `osimos-memory` installs `osimos-memory-hook`. Run `osimos-memory-hook --print-config codex` and merge the printed hooks into `~/.codex/hooks.json`. For Claude Code, run `osimos-memory-hook --print-config claude-code` and merge them into `~/.claude/settings.json`. Each command prints the absolute executable path for this installation. In Codex, review and trust the five definitions once in `/hooks`, then restart the session.

Start the host with `SPINE_URL` and `SPINE_TOKEN` set together, or use the selected Osimos profile’s private `env` file under `OSIMOS_HOME` (default `~/.osimos`). For an environment-only connection, set `PRINCIPAL_ID` and `MACHINE_ID` if they differ from `local` and the hostname. Hook settings contain no credentials.

The first user prompt requests memories. On resume or after compaction, the hook restores the current block. The prompt deadline defaults to three seconds. Set `OSIMOS_HOOK_TIMEOUT_SECONDS` in the host environment to change it, up to four seconds within the host’s five-second timeout. `MODEL_CONTEXT_TOKENS` sets the window used for scoring (default 32,768). When Memory is unavailable, the prompt proceeds silently. Capture events queue private pending work under the Osimos home. The next hook for the same Memory connection and identity retries it, even from a new session. Claude Code’s snippet is verified with recorded-format fixtures.
