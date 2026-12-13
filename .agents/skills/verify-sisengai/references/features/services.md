# Services and offer anchors

The Services page explains how clients can engage SisengAI (three ways-to-work tiers and a 3-step engagement process) and details all four core offers at stable anchor IDs linked directly from the homepage cards.

## Sub-features

- `services-hero` renders the Services headline, subtitle, and primary Google Meet booking button (`https://calendar.app.google/d7Ttfbm1Masri4vB8`).
- `services-tiers` displays three `.ways-to-work` cards (`Start with one conversation`, featured `Guided adoption` with `Most popular` badge, and `Ongoing guidance`), each linking to `contact.html`.
- `services-engagement` renders the 3-step `.engagement-grid` (`01 Google Meet call`, `02 Scope`, `03 Build & handover`).
- `services-anchors` exposes the four anchored offer sections: `#blueprint` (`Automation Blueprint`), `#automation` (`Workflow Automation`), `#assistant` (`AI Research & Personal Assistant`), and `#website` (`AI-enabled Website & On-site Chatbot`), each with a Google Meet CTA.

## How to get to it (user POV)

- Click `Services` in the top navbar from any page.
- Click `Explore services` in the homepage hero.
- Click any of the four offer cards on `/` to jump directly to `/services.html#blueprint`, `#automation`, `#assistant`, or `#website`.

## Driving it with verify-sisengai

Preconditions:

- `_site/` is freshly rendered via `quarto render`.
- `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` exits `0`.

- **Automated check.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check --routes /services.html`. Output reports `0` console/runtime errors, `0` broken images, `0` server 404s, and `0` broken internal links.
- **Anchor & tier verification.** Serve `_site/` via `preview`, open `/services.html` in an Orca headless tab (`$PAGE_ID`), and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({anchors: ['blueprint','automation','assistant','website'].map(id => Boolean(document.getElementById(id))), tiers: Array.from(document.querySelectorAll('.ways-to-work .service-card h3')).map(h => h.textContent.trim()), badge: document.querySelector('.tier-badge')?.textContent?.trim() || ''})" --json`. All four anchors return `true`, all three tier headings appear, and `badge` is `Most popular`.
- **Visual proof.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot --route /services.html --out /tmp/sisengai-services.png` and visually inspect the PNG to verify spacing, featured card highlight, and typography.

## Gotchas

- Homepage service cards link to `services.qmd#blueprint` (and `#automation`, `#assistant`, `#website`), which Quarto rewrites to `services.html#<id>`. Renaming or removing any of those four `id` attributes silently breaks homepage card jump-links without failing static file-existence checks.
- Every booking button on this page must point to the Google Calendar Meet URL (`https://calendar.app.google/d7Ttfbm1Masri4vB8`), never Calendly, WhatsApp, or Telegram.
