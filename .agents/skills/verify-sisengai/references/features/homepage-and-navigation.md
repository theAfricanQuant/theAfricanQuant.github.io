# Homepage and global navigation

The homepage introduces SisengAI's consulting offers, provides immediate Google Meet booking and service exploration links, lets visitors launch a website brief from an inline URL form, and shares the pinned navbar, search box, theme toggle, footer, and chat widget loader across the entire site.

## Sub-features

- `home-hero` displays the SisengAI headline, subtitle, Google Meet booking CTA, `Explore services` link, and credentials line without repeating the navbar logo inside the hero.
- `home-workflow-ribbon` renders the 3-step ribbon (`01 Find the friction`, `02 Build the system`, `03 Measure the relief`).
- `home-brief-form` normalizes bare domains (adding `https://`) and submits `GET free-website-brief.html?url=...`.
- `home-service-cards` displays the four offer cards (`Automation Blueprint`, `Workflow Automation`, `AI Personal Assistant`, `AI Website & Chatbot`) linking to anchored sections on `/services.html`.
- `nav-global` renders the pinned top navbar with the SisengAI logo home link, five primary nav links (`Services`, `Freebies`, `Blog`, `Resume`, `Book a call`), social icon links, navbar search textbox, and light/dark color-scheme toggle.
- `footer-and-widget` renders the footer copyright + `/privacy.html` link and loads the external SisengAI support widget (`chatbot-widget.html`) and GoatCounter snippet (`goatcounter.html`).

## How to get to it (user POV)

- Visit `/` (or `/index.html`).
- Click the top-left SisengAI logo from any page on the site to return to `/`.
- Use the top navbar links (`Services`, `Freebies`, `Blog`, `Resume`, `Book a call`), navbar search box, or theme toggle from any page.

## Driving it with verify-sisengai

Preconditions:

- `_site/` is freshly rendered via `quarto render`.
- `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` exits `0`.

- **Automated route & console check.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check --routes /`. Output reports `0` console/runtime errors, `0` broken images, `0` server 404s, and `0` broken internal links.
- **Visual proof (light and dark themes).** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot --route / --theme light --out /tmp/sisengai-home-light.png` and `--theme dark --out /tmp/sisengai-home-dark.png`. Open both PNGs and confirm readable Playfair Display headings, Inter body copy, intact navbar logo, visible primary CTA button, and clean card grids.
- **Navbar & card link audit.** Start `preview`, open `/` in an Orca headless tab (`$PAGE_ID`), and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({nav: Array.from(document.querySelectorAll('.navbar-nav a.nav-link')).map(a => a.textContent.trim()), cards: Array.from(document.querySelectorAll('.service-card h3')).map(h => h.textContent.trim()), meetLinks: document.querySelectorAll('a[href=\"https://calendar.app.google/d7Ttfbm1Masri4vB8\"]').length})" --json`. Result lists all five nav labels, all four offer titles, and at least two Google Meet booking links.
- **Inline URL normalization check.** With `$PAGE_ID` on `/`, fill `#homepage-website-url` with `sisengai.com` and inspect the form's submit normalization or resulting navigation URL. Submitting normalizes the value to `https://sisengai.com` and navigates to `/free-website-brief.html?url=https%3A%2F%2Fsisengai.com`.
- **Navbar search check.** Run `orca eval --page "$PAGE_ID" --expression "Boolean(document.querySelector('#quarto-search'))" --json`. Result is `true` and `/search.json` serves HTTP `200`.

## Gotchas

- Submitting the homepage `.free-tool-form` navigates straight to `/free-website-brief.html?url=...`, which immediately auto-triggers a live `POST https://bot.sisengai.com/research/analyse` call if you do not intercept or avoid submitting live URLs.
- The SisengAI logo belongs exclusively in the top-left navbar home link; a second logo inside `.hero-section` violates the site's design rules.
- Light (`html/styles.scss`) and dark (`html/styles-dark.scss`) are completely separate SCSS files; a layout or contrast fix in one does not carry over to the other.
