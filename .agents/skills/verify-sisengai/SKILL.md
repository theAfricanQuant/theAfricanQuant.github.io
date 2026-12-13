---
name: verify-sisengai
description: "Verify the SisengAI Quarto website (www.sisengai.com) end-to-end against its rendered _site output using deterministic local HTTP serving and Orca's headless browser. Use before claiming any QMD, SCSS, navigation, form, or Quarto build change works."
---

# Verify SisengAI

SisengAI (`theAfricanQuant/theAfricanQuant.github.io`) is a static Quarto service-business website published to `www.sisengai.com`. Its user-facing surface is HTML/CSS/JS rendered into `_site/` (dual light/dark Bootstrap+Quarto themes, navbar search, embedded PDF CV, client-side forms posting to `https://bot.sisengai.com`, and the on-site chatbot widget).

This skill is written to be run cold mid-task by an agent that has never seen the repository. Follow the Proof Bar, never accept a shortcut from the Anti-Rationalization Table, and use the maintained [feature map](references/features/README.md) as the source of truth for user journeys.

## Lauren Tan's Proof Bar

A change to the SisengAI website is **not verified** unless all five items below are produced from the current working tree and observed directly:

1. **Clean render (`quarto render`):** `quarto render` (or `UV_PROJECT_ENVIRONMENT=/tmp/sisengai-venv uv run quarto render`) exits `0`, emits no `Theme file not found` warnings, and produces fresh `_site/` output without copying a local `.venv` into `_site/.venv`. (The known Quarto CSS-var export warning that writes `_quarto_internal_scss_error.scss` is non-fatal when exit code is `0`; restore `_quarto_internal_scss_error.scss` before committing.)
2. **Healthy environment (`doctor`):** `verify_sisengai.py doctor` exits `0`, verifying `_quarto.yml`, configured local theme/include source files, `quarto`, `python3`, loopback HTTP binding, presence/completeness of `_site/` (with no `_site/.venv` contamination; freshness comes from running `quarto render` first), and a reachable Orca headless runtime.
3. **Zero runtime console errors and zero broken links/fragments (`check`):** `verify_sisengai.py check` exits `0` across both scopes:
   - **Static audit (all rendered pages):** all rendered `.html` files in `_site/` (including every blog post and `/404.html`), checking required outputs, configured theme/include files, non-empty pages, `<title>`, relative and same-origin `site-url` links, `srcset` candidates, and HTML `#id` / `<a name>` fragments.
   - **Live Orca headless check (10 core entry routes by default, configurable via `--routes`):** verifies HTTP `200` main-document navigation (preserving directory trailing-slash `301` redirects), final local URL, active error-collector instrumentation, `0` console/page/unhandled-rejection/resource errors within the `--wait-ms` observation window (default `900` ms), `0` broken images (`naturalWidth === 0`), `0` local HTTP 404s, and `0` broken live internal links/fragments.
4. **Live rendered visual proof (`screenshot` + inspection):** `verify_sisengai.py screenshot --route <route> --out /tmp/...png` verifies HTTP `200`, final local URL, and non-empty title before saving a PNG captured from the locally served `_site/`, and the agent **visually opens and inspects that PNG** (for example via `read_file`) to confirm layout, typography, contrast, and visible content — not blank, unstyled, or broken.
5. **Clean teardown and working tree:** Temporary headless browser tabs (verified via `orca tab list --json`) and local HTTP servers are closed cleanly, proof artifacts remain intact in `/tmp/...` (never committed), and `git status` shows no stray `_site/` or `_quarto_internal_scss_error.scss` edits.

## Addy Osmani's Anti-Rationalization Table

| Rationalization | Why it fails | Required counter-action |
| --- | --- | --- |
| "`quarto render` passed, so the site works." | `quarto render` passing != working site. A missing dark theme emits only `WARN: Theme file not found` with exit `0`, and broken inline JS, missing assets, broken `#id` anchors, or blank embeds still exit `0` during build. | Run `doctor`, run `check` in Orca's headless browser (zero console errors + zero 404s/broken fragments), and capture + visually inspect a live screenshot. |
| "I checked the HTML file on disk with `grep`." | Reading raw HTML does not execute page scripts, load CSS/fonts, resolve relative asset paths over HTTP, or catch runtime `console.error` / `TypeError`. | Serve `_site/` over localhost and run `verify_sisengai.py check` + `screenshot`. |
| "The static link audit passed, so I can skip Orca." | Static HTML parsing cannot detect runtime DOM exceptions, broken dynamically injected widgets, collapsed layouts, or dark-theme regressions. | Run full `verify_sisengai.py check` (without `--static-only`) and `screenshot` locally. Reserve `--static-only` strictly for GitHub Actions CI where Orca is unavailable. |
| "`orca exec --command errors` returned `[]`, so there are no JS errors." | Unprimed native buffers can miss first-route errors, and un-cleared buffers can leak errors across routes. | Always use `verify_sisengai.py check`, which opens on a clean init page, primes and clears native `console`/`errors` per route, injects an early pre-`<script>` collector in memory without mutating `_site/`, and deduplicates across both sources. |
| "I only edited light theme (`html/styles.scss`) or one QMD line." | SisengAI maintains two complete, separate stylesheets (`html/styles.scss` and `html/styles-dark.scss`) and shared navbar/footer includes across all rendered pages. | Verify both themes when touching styles (`screenshot --theme light` and `--theme dark`) and run full `check`. |
| "The screenshot file is non-empty, so it looks fine." | A non-empty PNG can still be a broken layout, overlapping text, missing hero heading, or unstyled fallback page. | Open and visually inspect every captured PNG before reporting success. |
| "I'll skip `doctor` because the tools were working earlier." | Stale or `.venv`-contaminated `_site/`, a missing theme source, or an unreachable Orca runtime breaks assumptions silently. | Run `verify_sisengai.py doctor` first at the start of every verification pass and after any unexpected failure. |

## Launch

Render the site cleanly (never letting `uv` create an in-repo `.venv` that Quarto copies into `_site/.venv`), then serve `_site/` on an isolated ephemeral `127.0.0.1` port:

```sh
# Clean local render (uses system/PATH quarto directly since execute.freeze=true, eval=false):
quarto render

# Or if running through uv, keep the virtualenv outside the checkout:
UV_PROJECT_ENVIRONMENT=/tmp/sisengai-venv uv run quarto render

# Serve rendered _site/ on an ephemeral loopback port:
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py preview --port 0
```

- **Readiness signal:** `READY http://127.0.0.1:<port>/ (serving <repo>/_site; press Ctrl+C to stop)`.
- **Isolation:** Default `--port 0` binds an ephemeral loopback port so concurrent worktrees or verification runs never collide. Pass `--port 4173` only when you explicitly need a fixed port.
- **Note for one-shot commands:** `screenshot` and `check` start and stop their own ephemeral local HTTP server automatically; you do not need to leave `preview` running for them.
- **Teardown:** Send `SIGINT`/`SIGTERM` to the `preview` process PID you started. Never `pkill python3` or kill by process name.

## Doctor

Run this read-only prerequisite check after rendering and before driving the site (or whenever a run behaves unexpectedly):

```sh
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor
```

It verifies:
- `_quarto.yml` exists at the detected repository root.
- Every local theme/CSS and HTML include file configured in `_quarto.yml` (`html/styles.scss`, `html/styles-dark.scss`, `chatbot-widget.html`, `goatcounter.html`) exists on disk.
- `quarto` is on `PATH` and prints its version (flagging a warning if local version differs from `.github/workflows/publish.yml`).
- `python3` (>= 3.10) is available and can bind `127.0.0.1:0`.
- `_site/` is present, has all required rendered outputs (`index.html`, `services.html`, `freebies.html`, `free-website-brief.html`, `free-job-studio.html`, `contact.html`, `blog/index.html`, `resume/index.html`, `resume/RickyMacharm_CV_2026.pdf`, `privacy.html`, `about.html`, `404.html`, `search.json`, `sitemap.xml`), and has no foreign `_site/.venv` contamination. (Freshness comes from running `quarto render` before `doctor`.)
- `orca` is on `PATH` and `orca status` reports `runtimeReachable: true`.

In GitHub Actions CI (where Orca is absent), use `doctor --static-only`.

## Drive

### Standard verification pass (static all-pages audit + live 10-route browser check)

```sh
# 1. Confirm prerequisites, theme sources, and rendered output presence
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor

# 2. Run static audit (all 26 HTML pages) + live Orca headless check (10 core entry routes)
#    Increase --wait-ms (default 900) when verifying delayed/async runtime behavior.
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check

# 3. Capture live rendered screenshot(s) outside the git repo
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot \
  --route / \
  --out /tmp/sisengai-verify-homepage.png
```

### Interactive driving against a served preview

When driving interactive UI journeys from the [feature map](references/features/README.md) (form normalization, navbar search, dark-mode toggle, blog filtering), run `preview` in the background, note its `READY http://127.0.0.1:<port>/` URL, then drive Orca's headless browser by exact `--page <browserPageId>`:

```sh
PAGE_ID=$(orca tab create --headless --url "http://127.0.0.1:<port>/" --json | python3 -c 'import sys,json; print(json.load(sys.stdin)["result"]["browserPageId"])')
orca snapshot --page "$PAGE_ID"
orca eval --page "$PAGE_ID" --expression "document.title" --json
orca screenshot --page "$PAGE_ID" --format png --json
orca tab close --page "$PAGE_ID" --json
```

Prefer stable handles (`#homepage-website-url`, `#email-contact-form`, `#website-brief-form`, `#brief-reset`, navbar ARIA links, and `#blueprint`/`#automation`/`#assistant`/`#website` anchors) over brittle DOM indices or pixel coordinates.

## Evidence

- Store verification screenshots and logs in `/tmp/` (for example `/tmp/sisengai-verify-<slug>.png`), never inside the repository working tree.
- Evidence must survive cleanup: closing headless tabs and stopping the local HTTP server never deletes `--out` files.
- A complete proof bundle for a website change includes:
  1. Command + stdout + exit code of `verify_sisengai.py doctor`.
  2. Command + stdout + exit code of `verify_sisengai.py check` showing `0` nav/console/runtime errors, `0` broken images, `0` server 404s, `0` missing themes, and `0` broken internal links/fragments.
  3. Absolute path of each captured PNG screenshot and confirmation that you visually inspected it.
  4. When exercising a mapped interactive feature, both the user action and the resulting DOM/URL/ARIA state.
- Do not submit real contact emails or spam live `https://bot.sisengai.com` production endpoints during routine verification; verify client-side validation and DOM contracts locally unless explicitly testing live backend integration.

## Cleanup

- `screenshot` and `check` handle both `SIGINT` and `SIGTERM`, reconcile tab ownership across creation/cancellation via a unique session init URL, retry transient `orca tab close` failures, and fail explicitly (non-zero) if any tab created by the CLI remains open after teardown.
- If you manually opened an Orca tab during interactive driving, close only that tab with `orca tab close --page "$PAGE_ID" --json` and verify no stray tabs remain with `orca tab list --json`.
- If `quarto render` modified the tracked `_quarto_internal_scss_error.scss` file, restore it before committing:

```sh
git checkout -- _quarto_internal_scss_error.scss
```

- Never commit `_site/` (gitignored) or temporary `/tmp/*.png` screenshots.

## Helpers

Executable CLI: `.agents/skills/verify-sisengai/scripts/verify_sisengai.py` (Python 3 stdlib only, zero external packages). `--root <dir>` is accepted either globally before the subcommand (`verify_sisengai.py --root <dir> doctor`) or on any subcommand (`verify_sisengai.py doctor --root <dir>`).

| Subcommand | Purpose | Key flags |
| --- | --- | --- |
| `doctor` | Check prerequisites, theme sources, and `_site/` presence/completeness | `--static-only`, `--json`, `--root <dir>` |
| `preview` | Serve `_site/` locally with clean signal teardown | `--host 127.0.0.1`, `--port 0`, `--render`, `--quiet`, `--json`, `--root <dir>` |
| `screenshot` | Verify HTTP 200 route, capture PNG via Orca headless tab, tear down | `--route /`, `--out <file.png>`, `--theme light\|dark`, `--wait-ms 1200`, `--render`, `--json`, `--root <dir>` |
| `check` | Static audit (all rendered pages) + live Orca browser check (10 core routes default) | `--routes / /services.html ...`, `--static-only` \| `--skip-static` (mutually exclusive), `--wait-ms 900`, `--render`, `--json`, `--root <dir>` |

Offline regression tests for the CLI live at `.agents/skills/verify-sisengai/scripts/test_verify_sisengai.py` (`python3 -m unittest discover -s .agents/skills/verify-sisengai/scripts -v`).

## Feature Map & Maintenance

The maintained map of SisengAI's user-facing pages, navigation, and interactive flows lives in [references/features/README.md](references/features/README.md):

- [Homepage and global navigation](references/features/homepage-and-navigation.md)
- [Services and offer anchors](references/features/services.md)
- [Freebies hub, Website Chatbot, and Job Seeker Studio](references/features/freebies-and-website-chatbot.md)
- [Contact form and Google Meet booking](references/features/contact-and-booking.md)
- [Blog listing, Resume PDF, and static utility pages](references/features/blog-and-resume.md)

Keep this skill and feature map honest as the site evolves by running `/maintain-verification-skill`.
