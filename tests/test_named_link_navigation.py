"""Named addresses route to the same material, access policy and owner workspace."""

from urllib.parse import quote, urlsplit

from test_guest_view import csrf_from
from test_http import publish, sign_in
from test_http_security import upload_site
from test_link_previews import Tags


async def rename(client, material, name, headers, *, keep_previous=False):
    response = await client.patch(
        f"/api/v1/publications/{material['id']}/link",
        json={"name": name, "expected_name": material["link_name"], "keep_previous": keep_previous},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_guest_denial_uses_requested_share_path_without_revealing_access(application, client):
    material, bearer = await publish(application, client)
    owner = await sign_in(client)
    first = await rename(client, material, "private-note", owner)
    current = await rename(client, first, "current-note", owner, keep_previous=True)
    navigation = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    alias = urlsplit(first["stable_url"]).path
    for path in ("/p/missing-material", alias + "~0", alias + "?guest=1"):
        signed_in = await client.get(path, headers=navigation)
        assert signed_in.status_code == 404
        assert "This link is unavailable." in signed_in.text
        assert 'href="https://publish.test/">Back to the homepage</a>' in signed_in.text
        assert "Sign in</a>" not in signed_in.text
    cookie_name = application.state.config.owner_cookie
    previous_session = client.cookies.get(cookie_name)
    assert previous_session
    logged_out = await client.post("/api/v1/auth/logout", headers=owner)
    assert logged_out.status_code == 200
    client.cookies.set(cookie_name, previous_session, domain="publish.test")
    active = await client.get(alias, headers=navigation)
    assert active.status_code == 404
    assert "This link is unavailable." in active.text
    assert f'href="https://publish.test/login?return_to={quote(alias, safe="")}"' in active.text
    assert current["link_name"] not in active.text
    assert not any(key and key.startswith(("og:", "twitter:")) for key in Tags(active.text).meta)
    assert 'rel="canonical"' not in active.text
    assert "set-cookie" not in active.headers
    assert active.headers["cache-control"] == "no-store"
    assert "noindex" in active.headers["x-robots-tag"]
    probe = await client.get(alias + "?guest=1", headers=navigation)
    assert f'href="https://publish.test/login?return_to={quote(alias, safe="")}"' in probe.text

    response = await client.post(
        f"/api/v1/publications/{material['id']}/pause", headers=bearer, json={"paused": True},
    )
    assert response.status_code == 200
    paused = await client.get(alias, headers=navigation)
    assert paused.status_code == active.status_code and paused.content == active.content
    owner = await sign_in(client)
    retired = await client.delete(f"/api/v1/publications/{material['id']}/link/private-note", headers=owner)
    assert retired.status_code == 200
    client.cookies.clear()
    missing = await client.get(alias, headers=navigation)
    assert missing.status_code == active.status_code and missing.content == active.content
    plain = await client.get(alias)
    assert plain.status_code == 404 and plain.content == missing.content
    head = await client.head(alias, headers=navigation)
    assert head.status_code == 404 and not head.content
    assert head.headers["content-length"] == active.headers["content-length"]


async def test_renamed_site_opens_current_bytes_at_both_names_but_pinned_version_stays_fixed(application, client):
    old, _ = await upload_site(application, client, entry="index.html", html="previous revision")
    owner = await sign_in(client)
    sharing = f"/api/v1/publications/{old['id']}/revisions/{old['current_revision']}/sharing"
    shared = await client.post(sharing, json={"enabled": True}, headers=owner)
    assert shared.status_code == 200, shared.text
    pinned_url = shared.json()["data"]["version_url"]
    first = await rename(client, old, "release-notes", owner)
    await upload_site(
        application, client, entry="index.html", html="current revision", publication=old,
        supports_link_names=True,
    )
    latest = await rename(client, first, "release-notes-final", owner, keep_previous=True)
    assert latest["id"] == old["id"]

    legacy = await client.get(f"/viewer/{old['id']}", follow_redirects=False)
    assert legacy.headers["location"] == latest["stable_url"] + "?preview=tools"
    owner_view = await client.get(first["stable_url"], headers={
        "Accept": "text/html", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"
    }, follow_redirects=False)
    assert f'data-publication-id="{old["id"]}"' in owner_view.text
    client.cookies.clear()

    for link in (first["stable_url"], latest["stable_url"]):
        assert (await client.get(link)).text == "current revision"
    assert (await client.get(pinned_url)).text == "previous revision"
    inactive = await client.get(old["stable_url"], headers={"Accept": "text/html"}, follow_redirects=False)
    assert inactive.status_code == 404
    assert "This link is unavailable." in inactive.text
    assert "release-notes-final" not in inactive.text


async def test_kept_alias_reuses_password_gate_and_guest_counts(application, client):
    original, _ = await publish(application, client, access="password", password="a guest passphrase")
    owner = await sign_in(client)
    renamed = await rename(client, original, "named-report", owner, keep_previous=True)
    client.cookies.clear()

    crawler = {"User-Agent": "TelegramBot"}
    preview = await client.get(original["stable_url"], headers=crawler, follow_redirects=False)
    tags = Tags(preview.text).meta
    assert tags["og:url"] == original["stable_url"]
    assert tags["og:title"] == "Something worth opening."
    assert "named-report" not in preview.text and "Searchable description" not in preview.text

    gate = await client.get(original["stable_url"])
    assert 'type="password"' in gate.text
    await client.post(original["stable_url"], headers={"Origin": "https://publish.test"}, data={
        "csrf": csrf_from(gate), "password": "a guest passphrase",
    })
    assert (await client.get(renamed["stable_url"])).text == "<h1>Private result</h1>"
    detail_path = f"/api/v1/publications/{original['id']}"
    owner = await sign_in(client)
    assert (await client.get(detail_path)).json()["data"]["guest_open_count"] >= 1
    disabled = await client.delete(f"{detail_path}/link/{original['link_name']}", headers=owner)
    assert disabled.status_code == 200, disabled.text
    assert (await client.get(original["stable_url"], headers=crawler)).status_code == 404
