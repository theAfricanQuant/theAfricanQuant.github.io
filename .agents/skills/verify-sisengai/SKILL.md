---
name: verify-sisengai
description: "Verify the SisengAI Quarto website (www.sisengai.com) end-to-end against its rendered _site output using deterministic local HTTP serving and Orca's headless browser. Use before claiming any QMD, SCSS, navigation, form, or Quarto build change works."
---

# Verify SisengAI

SisengAI (`theAfricanQuant/theAfricanQuant.github.io`) is a static Quarto service-business website published to `www.sisengai.com`. Its user-facing surface is HTML/CSS/JS rendered into `_site/` (dual light/dark Bootstrap+Quarto themes, navbar search, embedded PDF CV, client-side forms posting to `https://bot.sisengai.com`, and the on-site chatbot widget).

This skill is written to be run cold mid-task by an agent that has never seen the repository. Follow the Proof Bar, never accept a shortcut from the Anti-Rationalization Table, and use the maintained [feature map](references/features/README.md) as the source of truth for user journeys.

## Lauren Tan's Proof Bar

A change to the SisengAI website is **not verified** unless all five items below are produced from the current working tree and observed directly:

1. **Healthy environment (`doctor`):** `verify_sisengai.py doctor` exits `0`, confirming `_quarto.yml`, `quarto`, `python3`, loopback HTTP binding, a fresh `_site/` build with all required pages/assets, and a reachable Orca headless runtime.
2. **Clean render (`quarto render`):** `quarto render` exits `0` and produces `_site/index.html` plus all rendered pages. (The known Quarto CSS-var export warning that writes `_quarto_internal_scss_error.scss` is non-fatal when exit code is `0`; restore `_quarto_internal_scss_error.scss` before committing.)
3. **Zero runtime console errors and zero broken links (`check`):** `verify_sisengai.py check` exits `0` across the served rendered routes in Orca's headless browser — `0` console/page/unhandled-rejection/resource errors, `0` broken images (`naturalWidth === 0`), `0` local HTTP 404s, and `0` broken internal links across all rendered HTML files.
4. **Live rendered visual proof (`screenshot` + inspection):** `verify_sisengai.py screenshot --route <route> --out /tmp/...png` writes a real PNG captured from the locally served `_site/`, and the agent **visually opens and inspects that PNG** (for example via `read_file`) to confirm layout, typography, contrast, and visible content — not blank, unstyled, or broken.
5. **Clean teardown and working tree:** Temporary headless browser tabs and local HTTP servers are closed cleanly, proof artifacts remain intact in `/tmp/...` (never committed), and `git status` shows no stray `_site/` or `_quarto_internal_scss_error.scss` edits.

## Addy Osmani's Anti-Rationalization Table

| Rationalization | Why it fails | Required counter-action |
| --- | --- | --- |
| "`quarto render` passed, so the site works." | `quarto render` passing != working site. Broken inline JS, missing static assets, bad SCSS cascade, broken navbar links, or blank embeds still exit `0` during build. | Run `doctor`, run `check` in Orca's headless browser (zero console errors + zero 404s), and capture + visually inspect a live screenshot. |
| "I checked the HTML file on disk with `grep`." | Reading raw HTML does not execute page scripts, load CSS/fonts, resolve relative asset paths over HTTP, or catch runtime `console.error` / `TypeError`. | Serve `_site/` over localhost and run `verify_sisengai.py check` + `screenshot`. |
| "The static link audit passed, so I can skip Orca." | Static HTML parsing cannot detect runtime DOM exceptions, broken dynamically injected widgets, collapsed layouts, or dark-theme regressions. | Run full `verify_sisengai.py check` (without `--static-only`) and `screenshot` locally. Reserve `--static-only` strictly for GitHub Actions CI where Orca is unavailable. |
| "`orca exec --command errors` returned `[]`, so there are no JS errors." | Orca's headless tab may not populate `agent-browser` console buffers on initial load without instrumentation. | Always use `verify_sisengai.py check`, which injects a read-only in-memory error collector in `<head>` (capturing `console.error`, `window.error`, `unhandledrejection`, and failed resource loads) without modifying `_site/` on disk. |
| "I only edited light theme (`html/styles.scss`) or one QMD line." | SisengAI maintains two complete, separate stylesheets (`html/styles.scss` and `html/styles-dark.scss`) and shared navbar/footer includes across 26 rendered pages. | Verify both themes when touching styles (`screenshot --theme light` and `--theme dark`) and run full `check` across all routes. |
| "The screenshot file is non-empty, so it looks fine." | A 40 KB PNG can still be a broken layout, overlapping text, missing hero heading, or unstyled fallback page. | Open and visually inspect every captured PNG before reporting success. |
| "I'll skip `doctor` because the tools were working earlier." | Stale `_site/`, an unreachable Orca runtime, or a switched branch breaks assumptions silently. | Run `verify_sisengai.py doctor` first at the start of every verification pass and after any unexpected failure. |

## Launch

Render the site once, then serve `_site/` on an isolated ephemeral `127.0.0.1` port:

```sh
quarto render
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py preview --port 0
```

- **Readiness signal:** `READY http://127.0.0.1:<port>/ (serving <repo>/_site; press Ctrl+C to stop)`.
- **Isolation:** Default `--port 0` binds an ephemeral loopback port so concurrent worktrees or verification runs never collide. Pass `--port 4173` only when you explicitly need a fixed port.
- **Note for one-shot commands:** `screenshot` and `check` start and stop their own ephemeral local HTTP server automatically; you do not need to leave `preview` running for them.
- **Teardown:** Send `SIGINT`/`SIGTERM` to the `preview` process PID you started. Never `pkill python3` or kill by process name.

## Doctor

Run this read-only prerequisite check before driving the site or whenever a run behaves unexpectedly:

```sh
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor
```

It verifies:
- `_quarto.yml` exists at the detected repository root.
- `quarto` is on `PATH` and prints its version (flagging a warning if local version differs from `.github/workflows/publish.yml`).
- `python3` (>= 3.10) is available and can bind `127.0.0.1:0`.
- `_site/` exists and contains all required rendered pages and assets (`index.html`, `services.html`, `freebies.html`, `free-website-brief.html`, `free-job-studio.html`, `contact.html`, `blog/index.html`, `resume/index.html`, `resume/RickyMacharm_CV_2026.pdf`, `privacy.html`, `about.html`, `404.html`, `search.json`, `sitemap.xml`).
- `orca` is on `PATH` and `orca status` reports `runtimeReachable: true`.

In GitHub Actions CI (where Orca is absent), use `doctor --static-only`.

## Drive

### Standard verification pass (all routes + live browser)

```sh
# 1. Confirm prerequisites and rendered output
python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor

# 2. Run static link/asset audit + live Orca headless console & link checks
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
  2. Command + stdout + exit code of `verify_sisengai.py check` showing `0` console/runtime errors, `0` broken images, `0` server 404s, and `0` broken internal links.
  3. Absolute path of each captured PNG screenshot and confirmation that you visually inspected it.
  4. When exercising a mapped interactive feature, both the user action and the resulting DOM/URL/ARIA state.
- Do not submit real contact emails or spam live `https://bot.sisengai.com` production endpoints during routine verification; verify client-side validation and DOM contracts locally unless explicitly testing live backend integration.

## Cleanup

- `screenshot` and `check` close their Orca headless tab by exact `browserPageId` and shut down their local HTTP server inside `finally` blocks automatically.
- If you manually opened an Orca tab during interactive driving, close only that tab with `orca tab close --page "$PAGE_ID" --json` and verify no stray tabs remain with `orca tab list --json`.
- If `quarto render` modified the tracked `_quarto_internal_scss_error.scss` file, restore it before committing:

```sh
git checkout -- _quarto_internal_scss_error.scss
```

- Never commit `_site/` (gitignored) or temporary `/tmp/*.png` screenshots.

## Helpers

Executable CLI: `.agents/skills/verify-sisengai/scripts/verify_sisengai.py` (Python 3 stdlib only, zero external packages).

| Subcommand | Purpose | Key flags |
| --- | --- | --- |
| `doctor` | Check prerequisites and `_site/` completeness | `--static-only`, `--json`, `--root <dir>` |
| `preview` | Serve `_site/` locally with clean signal teardown | `--host 127.0.0.1`, `--port 0`, `--render`, `--quiet`, `--json` |
| `screenshot` | Serve `_site/`, open Orca headless tab, save PNG, tear down | `--route /`, `--out <file.png>`, `--theme light\|dark`, `--wait-ms 1200`, `--render`, `--json` |
| `check` | Static link/asset audit + live Orca console/runtime error & link checks | `--routes / /services.html ...`, `--static-only`, `--skip-static`, `--wait-ms 900`, `--render`, `--json` |

## Feature Map & Maintenance

The maintained map of SisengAI's user-facing pages, navigation, and interactive flows lives in [references/features/README.md](references/features/README.md):

- [Homepage and global navigation](references/features/homepage-and-navigation.md)
- [Services and offer anchors](references/features/services.md)
- [Freebies hub, Website Chatbot, and Job Seeker Studio](references/features/freebies-and-website-chatbot.md)
- [Contact form and Google Meet booking](references/features/contact-and-booking.md)
- [Blog listing, Resume PDF, and static utility pages](references/features/blog-and-resume.md)

Keep this skill and feature map honest as the site evolves by running `/maintain-verification-skill`.
