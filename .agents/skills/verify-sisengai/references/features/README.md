# SisengAI verification feature map

This directory is the maintained source for verifying the user-facing behavior of the SisengAI Quarto website (`www.sisengai.com`). Read this index before driving the site, then use the matching feature file as the recipe.

## Baseline preconditions

- Render the current branch locally with `quarto render` (or `UV_PROJECT_ENVIRONMENT=/tmp/sisengai-venv uv run quarto render`) so `_site/` reflects working-tree changes without creating a repo-local `.venv` that Quarto copies into `_site/.venv`.
- Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` and require exit code `0` (Quarto, Python 3, loopback HTTP, `_site/` completeness, and reachable Orca runtime).
- Serve `_site/` over loopback HTTP (`127.0.0.1` ephemeral port via `verify_sisengai.py`); never verify rendered HTML via `file://` URLs.
- Keep verification evidence (PNG screenshots, JSON outputs) in `/tmp/` outside the repository.
- Never submit live spam to production endpoints (`https://bot.sisengai.com/contact` or `/research/analyse`) during routine local verification unless explicitly testing live backend integration.

## Driving conventions

- Start every recipe from a freshly rendered `_site/` and passing `doctor` check.
- Use `.agents/skills/verify-sisengai/scripts/verify_sisengai.py` for `doctor`, `preview`, `screenshot`, and `check`.
- For interactive browser steps, open an isolated Orca headless tab (`orca tab create --headless --url ... --json`), capture its `browserPageId`, pass `--page "$PAGE_ID"` to every command (`goto`, `snapshot`, `eval`, `screenshot`), and close that exact tab with `orca tab close --page "$PAGE_ID" --json`.
- Prefer stable handles (element IDs like `#homepage-website-url`, `#email-contact-form`, `#website-brief-form`, ARIA roles/names, and route/anchor paths) over DOM positions or pixel coordinates.
- Confirm evidence files still exist in `/tmp/` after closing tabs and stopping preview servers.

## Proof and skip reporting

- UI proof combines `verify_sisengai.py check` (zero console/page/resource errors, zero broken images, zero broken internal links) with a visually inspected PNG screenshot from `verify_sisengai.py screenshot`.
- Interactive proof captures both the user action and the resulting observable DOM, URL, or ARIA state.
- Record the feature ID and entry point tested with every artifact.
- Report any unreachable live external dependency (such as an offline `bot.sisengai.com` backend) with the exact command attempted and the unmet precondition; never claim a skipped backend call as verified.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with verify-sisengai` starts with `Preconditions:` and uses labeled bullets pairing each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

- [Homepage and global navigation](./homepage-and-navigation.md) covers the hero, primary CTAs, workflow ribbon, inline Website Brief handoff form, service overview cards, navbar (links, search, theme toggle, social links), footer, and global chat widget loader.
- [Services and offer anchors](./services.md) covers `/services.html`, the three ways-to-work tier cards, the 3-step engagement grid, and the four anchored service sections (`#blueprint`, `#automation`, `#assistant`, `#website`).
- [Freebies hub, Website Chatbot, and Job Seeker Studio](./freebies-and-website-chatbot.md) covers `/freebies.html` (including the permanent coming-soon card), `/free-website-brief.html` (URL normalization, `?url=` handoff, wait/chat/reset states), and `/free-job-studio.html`.
- [Contact form and Google Meet booking](./contact-and-booking.md) covers `/contact.html` direct email validation, honeypot field preservation, live status region, and Google Calendar Meet booking links.
- [Blog listing, Resume PDF, and static utility pages](./blog-and-resume.md) covers `/blog/index.html` grid/filter/categories and posts, `/resume/index.html` embedded + downloadable `RickyMacharm_CV_2026.pdf`, and `/privacy.html`, `/about.html`, and `/404.html`.
