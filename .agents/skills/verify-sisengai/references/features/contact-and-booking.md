# Contact form and Google Meet booking

The Contact page lets visitors send a private email note directly to SisengAI through a validated browser form backed by `https://bot.sisengai.com/contact`, alongside the site-wide Google Calendar Meet booking links.

## Sub-features

- `contact-form-fields` renders `#email-contact-form` with required `#contact-name` (`minlength=2`), `#contact-email` (`type="email"`), `#contact-subject` (`minlength=3`), `#contact-message` (`minlength=10`), and `#contact-submit`.
- `contact-honeypot` preserves the visually hidden `<p class="contact-honeypot" aria-hidden="true">` wrapper and its `#contact-company` (`name="company"`, `tabindex="-1"`) spam-trap input included in the JSON payload.
- `contact-status-region` provides an accessible live status element (`#contact-form-status`, `role="status"`, `aria-live="polite"`) for sending, success, and error feedback.
- `contact-validation` prevents submission via native `form.reportValidity()` when required fields are blank or malformed.

## How to get to it (user POV)

- Click `Book a call` in the top navbar from any page to open `/contact.html`.
- Click `Contact us` on any tier card on `/services.html` or `Suggest a freebie` on `/freebies.html`.
- Click a Google Meet booking button (`Book a 20-minute Google Meet call` on `/` and `/services.html`, or `Book a Google Meet call` on `/` closing CTA, `/services.html`, and `/free-job-studio.html`) to open `https://calendar.app.google/d7Ttfbm1Masri4vB8`.

## Driving it with verify-sisengai

Preconditions:

- `_site/` is freshly rendered via `quarto render`.
- `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py doctor` exits `0`.

- **Automated route & console check.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py check --routes /contact.html`. Output reports `0` console/runtime errors, `0` broken images, and `0` server 404s.
- **Inspect form fields, honeypot, and validation contract.** Serve `_site/` via `preview`, open `/contact.html` in `$PAGE_ID`, and run `orca eval --page "$PAGE_ID" --expression "JSON.stringify({fields: ['#contact-name','#contact-email','#contact-subject','#contact-message','#contact-company','#contact-submit','#contact-form-status'].map(s => Boolean(document.querySelector(s))), validWhenEmpty: document.querySelector('#email-contact-form').checkValidity(), honeypotTabIndex: document.querySelector('#contact-company').tabIndex})" --json`. Every selector returns `true`, `validWhenEmpty` is `false`, and `honeypotTabIndex` is `-1`.
- **Visual proof.** Run `python3 .agents/skills/verify-sisengai/scripts/verify_sisengai.py screenshot --route /contact.html --out /tmp/sisengai-contact.png` and visually inspect the PNG to confirm the honeypot field is visually hidden and all four visible fields plus submit button render cleanly.

## Gotchas

- Do **not** submit a real filled form during automated verification — the form posts directly to `https://bot.sisengai.com/contact`, which sends real Gmail SMTP mail and rate-limits submissions to 5 per IP per hour (and enforces the production SisengAI `Origin` allowlist, returning HTTP `403` from `http://127.0.0.1`).
- Never remove `#contact-company` or omit `company` from the JSON payload; the backend expects the honeypot key.
