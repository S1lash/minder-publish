"""Render trusted access screens for materials and hosted applications."""

from __future__ import annotations

import hashlib
import html
import json
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlencode

from starlette.responses import HTMLResponse

from .brand import LANGUAGE_ICON, LOCKUP, SYSTEM_CSS, THEME_CSS, THEME_ICON
from .previews import is_preview_request, metadata
from .source_footer import source_footer


MESSAGES = json.loads((Path(__file__).parent / "web" / "messages.json").read_text(encoding="utf-8"))


def preferences(request):
    language = request.cookies.get("mp_lang", "en")
    theme = request.cookies.get("mp_theme", "system")
    return (
        language if language in ("en", "ru", "es", "fr") else "en",
        theme if theme in ("system", "light", "dark") else "system",
    )


def text(request, key):
    language, _ = preferences(request)
    return html.escape(MESSAGES.get(key, {}).get(language, key))


def _preference_controls(request, language, theme, binary_theme):
    def translated(key):
        return text(request, key)

    def icon(paths):
        return (
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{paths}</svg>'
        )

    icons = {
        "language": LANGUAGE_ICON,
        "theme": THEME_ICON,
        "system": icon('<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8m-4-4v4"/>'),
        "light": icon('<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>'),
        "dark": icon('<path d="M20.5 14A9 9 0 0 1 10 3.5 9 9 0 1 0 20.5 14Z"/>'),
    }
    return_to = html.escape(
        request.url.path
        + ("?guest=1" if request.query_params.get("guest") == "1" else ""),
        quote=True,
    )

    def preference_control(name, label, selected, options, other_name, other_value):
        buttons = "".join(
            f'<button type="submit" name="{name}" value="{value}"'
            + (' aria-current="true"' if selected == value else "")
            + f'>{option_icon}<span>{option_label}</span>'
            + ('<span class="chosen" aria-hidden="true">✓</span>' if selected == value else "")
            + '</button>'
            for value, option_label, option_icon in options
        )
        summary_icon = icons["language"] if name == "language" else icons["theme"]
        return (
            '<details class="preference" name="guest-preferences">'
            f'<summary aria-label="{label}">{summary_icon}'
            f'<span class="preference-tooltip" aria-hidden="true">{label}</span></summary>'
            f'<div class="preference-panel"><p>{label}</p>'
            '<form method="post" action="/p/_preferences">'
            f'<input type="hidden" name="return_to" value="{return_to}">'
            f'<input type="hidden" name="{other_name}" value="{other_value}">'
            f'{buttons}</form></div></details>'
        )

    controls = preference_control(
        "language", translated("Language"), language,
        [(code, label, "") for code, label in (
            ("en", "English"), ("ru", "Русский"), ("es", "Español"), ("fr", "Français")
        )],
        "theme", theme,
    )
    if binary_theme:
        theme_buttons = "".join(
            f'<button class="gate-theme-{value}" type="submit" name="theme" value="{value}" '
            f'aria-label="{translated("Theme")}: {translated("Change theme")} — {translated(label)}">'
            f'{icons["theme"]}</button>'
            for value, label in (("light", "Light"), ("dark", "Dark"))
        )
        controls += (
            '<form class="gate-theme-toggle" method="post" action="/p/_preferences">'
            f'<input type="hidden" name="return_to" value="{return_to}">'
            f'<input type="hidden" name="language" value="{language}">'
            f'{theme_buttons}</form>'
        )
    else:
        controls += preference_control(
            "theme", translated("Theme"), theme,
            [(value, translated(label), icons[value]) for value, label in (
                ("system", "System"), ("light", "Light"), ("dark", "Dark")
            )],
            "language", language,
        )
    return f'<div class="preferences">{controls}</div>'


def gate_page(
    config, request, key, status=200, body="", *, publication=None, canonical=None,
    attribution=False, binary_theme=False, preview_enabled=True, controls_enabled=True, enhance=False,
    include_metadata=True, form_action="'self'", frame_ancestors="'none'",
    referrer_policy="same-origin", script=None,
):
    language, theme = preferences(request)
    title = text(request, key)
    footer = source_footer(
        config.source_url,
        translate=lambda label: MESSAGES[label][language],
        project_url=config.project_url or (config.base_url + "/" if not config.source_url else ""),
    ) if attribution else ""
    enhancement = (
        '<script type="module" src="/static/gate-preferences.js"></script>'
        if enhance
        else ""
    )
    script_sources = ["'self'"] if enhance else []
    if script:
        digest = b64encode(hashlib.sha256(script.encode()).digest()).decode()
        script_sources.append(f"'sha256-{digest}'")
    script_policy = f"script-src {' '.join(script_sources)}; " if script_sources else ""
    images = f"img-src {config.base_url}; " if include_metadata else ""
    head_metadata = (
        metadata(config, publication, gate=True, canonical=canonical, enabled=preview_enabled)
        if include_metadata else ""
    )
    controls = _preference_controls(request, language, theme, binary_theme) if controls_enabled else ""
    inline_script = f"<script>{script}</script>" if script else ""
    return HTMLResponse(
        f"""<!doctype html>
<html lang="{language}" data-theme="{theme}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
{head_metadata}
<meta name="color-scheme" content="{theme if theme != "system" else "light dark"}">
<title>{title} · minder publish.</title>
<style>
{THEME_CSS}{SYSTEM_CSS}
body{{padding-block:76px 28px}}
.password-hint{{color:var(--muted);overflow-wrap:anywhere}}
.gate-form{{display:grid;gap:18px}}
.gate-field{{display:grid;gap:8px}}
.gate-form label{{font-size:13px;color:var(--muted)}}
.gate-form input:not([type=hidden]){{width:100%;min-width:0;min-height:44px;padding:10px 12px;border:1px solid var(--field-line);border-radius:var(--radius-control);background:var(--surface);color:var(--ink);font:inherit}}
.gate-form input[aria-invalid="true"]{{border-color:var(--danger)}}
.gate-error{{margin:0;padding:8px 12px;border-radius:var(--radius-control);background:var(--dangerBg);color:var(--danger);font-size:14px;overflow-wrap:anywhere}}
.has-attribution{{grid-template-rows:1fr auto;row-gap:16px;padding-block-end:max(8px,env(safe-area-inset-bottom))}}
.source-footer{{text-align:center}}.source-footer a{{display:inline-flex;justify-content:center;align-items:center;gap:7px;min-height:44px;color:var(--muted);font-size:13px;text-decoration:none}}.source-footer .project-attribution{{text-decoration:underline;text-underline-offset:3px}}.source-footer a:hover{{color:var(--ink);text-decoration:underline}}.source-footer svg{{width:15px;height:15px;flex:none}}
.preferences{{position:fixed;top:max(16px,env(safe-area-inset-top));right:max(16px,env(safe-area-inset-right));display:flex;gap:4px;z-index:1}}
.gate-theme-toggle button{{display:none;width:44px;height:44px;padding:0;border:0;border-radius:var(--radius-control);background:transparent;color:var(--muted);cursor:pointer;place-items:center}}
.gate-theme-toggle button:hover{{background:var(--surface2);color:var(--ink)}}.gate-theme-toggle svg{{width:21px;height:21px}}
:root[data-theme="light"] .gate-theme-dark,:root[data-theme="dark"] .gate-theme-light{{display:grid}}
@media(prefers-color-scheme:light){{:root[data-theme="system"] .gate-theme-dark{{display:grid}}}}
@media(prefers-color-scheme:dark){{:root[data-theme="system"] .gate-theme-light{{display:grid}}}}
.preference{{position:relative}}.preference summary{{width:44px;height:44px;display:grid;place-items:center;list-style:none;border-radius:var(--radius-control);cursor:pointer;color:var(--muted)}}.preference summary::-webkit-details-marker{{display:none}}.preference summary:hover,.preference[open] summary{{background:var(--surface2);color:var(--ink)}}.preference svg{{width:21px;height:21px;flex:none}}
.preference-tooltip{{position:absolute;right:0;top:50px;white-space:nowrap;font-size:12px;padding:5px 9px;border-radius:var(--radius-control);background:var(--ink);color:var(--canvas);pointer-events:none;opacity:0}}
.preference:not([open]) summary:hover .preference-tooltip,.preference:not([open]) summary:focus-visible .preference-tooltip{{opacity:1}}
.preference-panel{{position:absolute;right:0;top:52px;width:190px;max-width:calc(100vw - 32px);padding:8px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-panel);box-shadow:var(--floating-shadow)}}.preference-panel p{{margin:4px 10px 8px;font-size:12px;font-weight:600;color:var(--muted)}}
.preference-panel button{{display:flex;align-items:center;gap:10px;width:100%;min-height:44px;padding:10px;border:0;border-radius:var(--radius-control);background:transparent;color:var(--ink);font:14px/1.4 system-ui;text-align:left;cursor:pointer}}.preference-panel button:hover,.preference-panel button[aria-current=true]{{background:var(--surface2)}}.preference-panel svg{{width:18px;height:18px}}.chosen{{margin-left:auto;color:var(--accent);font-weight:700}}
@media(max-width:360px){{.preferences{{right:12px;top:12px}}}}
</style>{enhancement}</head><body{' class="has-attribution"' if footer else ''}>
{controls}
<main class="system-card">{LOCKUP}<h1>{title}</h1>{body}</main>
{footer}{inline_script}
</body></html>""",
        status_code=status,
        headers={
            # no-referrer serializes native form POST Origin as null in browsers.
            # Keep strict Origin checks while withholding cross-origin referrers.
            "Referrer-Policy": referrer_policy,
            "Content-Security-Policy": (
                f"default-src 'none'; {script_policy}{images}style-src 'unsafe-inline'; "
                f"form-action {form_action}; base-uri 'none'; frame-ancestors {frame_ancestors}"
            ),
        },
    )


def password_form(request, csrf, *, hint=None, wrong_password=False):
    clue = f'<p id="password-hint" class="password-hint">{html.escape(hint)}</p>' if hint else ""
    error = (
        f'<p id="password-error" class="gate-error" role="alert">{text(request, "Incorrect material password. Try again.")}</p>'
        if wrong_password else ""
    )
    descriptions = " ".join(identifier for identifier, content in (
        ("password-error", error), ("password-hint", clue)
    ) if content)
    described_by = f' aria-describedby="{descriptions}"' if descriptions else ""
    invalid = ' aria-invalid="true" autofocus' if wrong_password else ""
    return (
        f'{clue}<form class="gate-form" method="post"><input type="hidden" name="csrf" value="{csrf}">'
        f'<div class="gate-field"><label for="material-password">{text(request, "Password")}</label>'
        '<input id="material-password" name="password" type="password" autocomplete="current-password" '
        f'maxlength="1024"{described_by}{invalid} required>{error}</div>'
        f'<button class="system-action">{text(request, "Open")}</button></form>'
    )


def unavailable_page(config, request, *, control_origin=True, status=404):
    """Render a denial using the request address and no publication data."""
    crawler = is_preview_request(request)
    principal = getattr(request.state, "principal", None)
    if control_origin and not (principal and principal.owner):
        label = "Sign in"
        destination = config.base_url + "/login"
        if request.url.path.startswith("/p/"):
            # The login continuation accepts the share address, with no author path or query.
            share_path = "/".join(request.url.path.split("/", 3)[:3])
            destination += "?" + urlencode({"return_to": share_path})
    else:
        # Isolated origins cannot observe the host-bound owner session.
        label, destination = "Back to the homepage", config.base_url + "/"
    link = f'<a href="{html.escape(destination, quote=True)}">{text(request, label)}</a>'
    response = gate_page(
        config, request, "This link is unavailable.", status, "" if crawler else link,
        include_metadata=False, attribution=not crawler,
        controls_enabled=control_origin and not crawler, enhance=control_origin and not crawler,
        form_action="'self'" if control_origin else "'none'",
    )
    response.headers.update({
        "Cache-Control": "no-store",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
        "Vary": "Accept, Cookie, User-Agent, Sec-Fetch-Mode, Sec-Fetch-Dest",
    })
    return response
