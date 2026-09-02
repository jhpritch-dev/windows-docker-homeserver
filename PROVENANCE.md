# Image provenance on Hearth

Every hand-built image running here must be traceable back to a commit. Three canary
invariants enforce it, and they check three genuinely different things:

| invariant | asks |
|---|---|
| `image_source_in_git` | does the image CLAIM a commit? (`org.opencontainers.image.revision`) |
| `source_digest` | does the deployed code match a recorded baseline? |
| `deployed_source_in_git` | does the claim survive checking AGAINST GIT ITSELF? |

The third is the one with teeth: a label is only worth what verifying it costs.

## Building

    .\build-provenance.ps1 -Context bifrost-kb -Tag bifrost/knowledge-base:1.21

Stamps `org.opencontainers.image.revision` from `git rev-parse --short HEAD` and **refuses to
stamp a dirty context**. `-AllowDirty` stamps `<sha>-dirty`, which the canary rejects on
purpose -- the point is that the label cannot lie. The dirty check is scoped to the CONTEXT,
not the repo, because this tree carries a long tail of unrelated local files.

## Cutting over

    .\cutover-provenance.ps1 -Service kb|execsvc|both

Probes before and after, and RENAMES the previous container rather than removing it, so
rollback is a rename. `bifrost-execsvc`'s full run configuration lives in that script and
nowhere else -- it is not in docker-compose.yml. Its static IP `172.31.240.240` on the
internal `bifrost-sandbox` network is how the k3d node reaches the sandbox; an inexact
recreate silently breaks the router's execution path.

`bifrost-kb` is declared in compose but the pre-2026-09-02 container was hand-run and carried
no `com.docker.compose.*` labels, which is why `docker compose up -d` hit a name conflict
instead of recreating it. Renaming let compose adopt it.

## The contexts

`bifrost-kb/`, `pk-kb-bridge/`, `paperless-kb-bridge/`, `bifrost-execsvc/`. Each holds only
what its Dockerfile copies, plus a deny-by-default `.dockerignore`.

Sources were recovered, not authored: layer commands from `docker image history --no-trunc`,
files extracted byte-exact from the RUNNING containers, and `bifrost-execsvc`'s six vendored
wheels copied out of its own image so the pip layer stays `--no-index` and cannot drift.

`.gitattributes` marks these paths `-text`. The sources are LF, except `patch_chroma.py`
which is mixed (1 CRLF, 10 LF) and carries a UTF-8 BOM. `core.autocrlf` is true on this
machine, so a plain checkout would rewrite those LF files to CRLF -- changing the bytes
landing in `/app` and turning `source_digest` red on a change nobody made. `-text`
disables the conversion in both directions.

*(Corrected 2026-09-02: this section previously said every source file was CRLF. It came
from a broken check whose pattern collapsed to empty and matched every line of every
file. Measure line endings by counting `
` against bare `
`, not with a grep whose
pattern you have not verified is non-empty.)*

## The invariant when touching a context

**A change that is not meant to alter the image must not alter the image.** Verify by
rebuilding and comparing `/app` byte-for-byte:

    docker run --rm --entrypoint sh --user root <image> -c 'cd /app && find . -maxdepth 1 -type f | sort | xargs sha256sum'

Verified this way on 2026-09-02 for the `.dockerignore` rollout -- all four images IDENTICAL
before and after, `bifrost-execsvc`'s `/opt/execsvc-vendor` included.

## Gotcha: deploying from Hearth breaks the third leg until Bifrost fetches

`deployed_source_in_git` asks **Bifrost** for the source at the claimed commit, because
Bifrost owns `D:\Projects\bifrost-router`. A router built and deployed from Hearth leaves
Bifrost without that commit, and the guard used to report every protected file as `not_in_git`
with `mismatched: []` -- it could not LOCATE the source, and its stated remedy ("rebuild from
a clean tree") did not apply. The guard now checks reachability first and fetches once before
concluding; only a commit still unreachable after a fetch is a breach.
