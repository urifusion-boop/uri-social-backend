"""
Unified Inbox — which accounts this workspace actually owns.

Two jobs, and they use DIFFERENT ids, which is the whole reason this file exists:

· **Routing an incoming webhook.** Meta keys `entry.id` on the Instagram professional
  account for Instagram, and on the Page for Messenger and Page comments. Look up the
  wrong one and a real customer message is dropped as "unconnected account".

· **Sending a reply.** Both platforms send through the PAGE with the page token. An
  Instagram reply posted to the Instagram user id fails.

So a channel account records both, and never conflates them. Tokens are reused from
the connection the user already made for publishing — a second OAuth prompt for the
same Page would be asking the user to grant what they have already granted.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.models.brand_account import BrandAccount

from .entities import CHANNEL_ACCOUNTS, Platform, now

SOCIAL_CONNECTIONS = "social_connections"


def _workspace_of(conn: dict) -> str:
    """The workspace a connection belongs to.

    A personal connection carries no brand_id, and the workspace is NOT the bare
    user id — it is the deterministic personal brand id the rest of the app uses.
    Comparing against the raw user id silently matches nothing.
    """
    brand_id = conn.get("brand_id")
    if brand_id:
        return brand_id
    return BrandAccount.personal_brand_id(conn.get("user_id") or "")


def channel_rows(conn: dict, workspace_id: str = "") -> list[dict]:
    """Turn one social connection into the channel accounts it provides.

    An Instagram connection provides TWO: the Instagram account (DMs and comments
    arrive under its id) and the Page behind it (Messenger and Page comments arrive
    under the Page's). Registering only one silently loses half the inbox.
    """
    token = conn.get("page_access_token") or ""
    page_id = str(conn.get("page_id") or "")
    ig_user_id = str(conn.get("ig_user_id") or "")
    workspace_id = workspace_id or _workspace_of(conn)
    if not token:
        return []

    rows: list[dict] = []
    if ig_user_id:
        rows.append({
            "workspace_id": workspace_id,
            "platform": Platform.INSTAGRAM.value,
            "external_account_id": ig_user_id,   # what webhooks key on
            "page_id": page_id,                  # what replies are sent through
            "access_token": token,
            "name": conn.get("username") or conn.get("account_name") or "",
        })
    if page_id:
        rows.append({
            "workspace_id": workspace_id,
            "platform": Platform.FACEBOOK.value,
            "external_account_id": page_id,
            "page_id": page_id,
            "access_token": token,
            "name": conn.get("page_name") or conn.get("account_name") or "",
        })
    return rows


def visible_rows(conn: dict, workspace_id: str = "") -> list[dict]:
    """The channel rows of a connection that the inbox still shows.

    A connection stays active for publishing when the inbox swaps it out for another
    account, so the swap is recorded on the connection (`inbox_hidden`: the channel
    platforms it no longer provides to the inbox) instead of disconnecting it."""
    hidden = set(conn.get("inbox_hidden") or [])
    return [r for r in channel_rows(conn, workspace_id) if r["platform"] not in hidden]


def _connected_at(conn: dict) -> datetime:
    for k in ("connected_at", "updated_at"):
        t = _naive_utc(conn.get(k))
        if t is not None:
            return t
    return datetime.min


def inbox_rows(conns: list[dict], workspace_id: str) -> list[tuple[dict, dict]]:
    """(connection, channel row) for the ONE account per platform the inbox shows.

    A workspace can end up with several connected Instagram accounts or Pages (earlier
    ones, ones connected for publishing or ads). The inbox shows the most recently
    connected one per platform, so a person who connects another account never sees
    the old one left beside it. The others stay connected for everything else."""
    best: dict[str, tuple[tuple, dict, dict]] = {}
    hidden_best: dict[str, tuple[tuple, dict, dict]] = {}
    for conn in conns:
        if _workspace_of(conn) != workspace_id:
            continue
        rank = (_connected_at(conn), str(conn.get("_id") or ""))
        shown = {r["platform"] for r in visible_rows(conn, workspace_id)}
        for row in channel_rows(conn, workspace_id):
            pool = best if row["platform"] in shown else hidden_best
            held = pool.get(row["platform"])
            if held is None or rank > held[0]:
                pool[row["platform"]] = (rank, conn, row)
    # A swapped-out account is hidden only so that its replacement is the one shown.
    # When every account for a platform is hidden (the replacement was disconnected,
    # or repeated swaps hid them all), hiding them all shows the person "0 connected"
    # with accounts that are plainly connected, and a reconnect could never fix it
    # because the flag survives the reconnect. So the newest one stands in.
    for platform, entry in hidden_best.items():
        best.setdefault(platform, entry)
    return [(c, r) for _, c, r in best.values()]


async def release_channels(db, workspace_id: str, platform: str = "",
                           external_account_id: str = "") -> int:
    """Give up this workspace's claim on channel accounts. Returns rows removed.

    Disconnecting a Page in Connected Accounts used to leave its inbox row
    behind, and a row is a CLAIM: the workspace keeps it even though it has no
    connection any more, so the next workspace to connect that Page becomes a
    second claimant and account_for_event drops every webhook for it. Releasing
    is therefore part of disconnecting, not a cleanup job.
    """
    q: dict[str, Any] = {"workspace_id": workspace_id}
    if platform:
        q["platform"] = platform
    if external_account_id:
        q["external_account_id"] = str(external_account_id)
    from .accounts import remember_numbers
    await remember_numbers(db, await db[CHANNEL_ACCOUNTS].find(q).to_list(50))
    result = await db[CHANNEL_ACCOUNTS].delete_many(q)
    if result.deleted_count:
        print(f"[Inbox] released {result.deleted_count} channel row(s) for "
              f"{workspace_id} {platform or 'all platforms'}", flush=True)
    return result.deleted_count


async def prune_stale_claims(db, workspace_id: str, external_account_id: str) -> int:
    """Drop OTHER workspaces' claims on an account they no longer connect.

    Only ever removes a row that nothing backs: the owning workspace must have
    no active social connection for that account. A workspace that still has
    one is left alone and the ambiguity stands — refusing to route is the right
    outcome there, because two live connections to one Page is a real conflict
    this cannot arbitrate.
    """
    rows = [r for r in await db[CHANNEL_ACCOUNTS].find(
        {"external_account_id": str(external_account_id)}).to_list(20)
        if r.get("workspace_id") != workspace_id]

    pruned = 0
    for row in rows:
        other = row.get("workspace_id")
        # Two equality lookups rather than one $or: the id is a page_id for a
        # Page row and an ig_user_id for an Instagram one, and either backing
        # connection keeps the claim alive.
        backing = (
            await db[SOCIAL_CONNECTIONS].find_one(
                {"connection_status": "active", "page_id": str(external_account_id)})
            or await db[SOCIAL_CONNECTIONS].find_one(
                {"connection_status": "active", "ig_user_id": str(external_account_id)})
        )
        if backing and _workspace_of(backing) == other:
            print(f"[Inbox] {other} still connects {external_account_id}; "
                  f"leaving its claim in place — routing stays ambiguous", flush=True)
            continue
        from .accounts import remember_numbers
        await remember_numbers(db, [row])
        # Deleted by the natural key (workspace + platform + account), which is
        # what makes a row unique, rather than by _id.
        await db[CHANNEL_ACCOUNTS].delete_one({
            "workspace_id": other,
            "platform": row.get("platform"),
            "external_account_id": str(external_account_id),
        })
        pruned += 1
        print(f"[Inbox] pruned stale claim on {external_account_id} held by "
              f"{other} (no active connection backs it)", flush=True)
    return pruned


async def link_workspace_channels(db, user_id: str, workspace_id: str) -> dict:
    """Register this workspace's connected accounts with the inbox. Safe to re-run.

    Re-running is the normal case, not an edge one: tokens are refreshed and Pages are
    reconnected, and the inbox must pick up the new token without creating a second
    row that webhooks might match instead.
    """
    q: dict[str, Any] = {"connection_status": "active",
                         "platform": {"$in": ["instagram", "facebook"]}}
    conns = await db[SOCIAL_CONNECTIONS].find(q).to_list(200)

    linked: list[dict] = []
    # Why a link found nothing matters: no connections at all is a different
    # problem from connections that belong to another workspace, and without
    # this the caller cannot tell them apart.
    skipped: list[str] = [_workspace_of(c) for c in conns if _workspace_of(c) != workspace_id]
    selected = inbox_rows(conns, workspace_id)
    for _conn, row in selected:
        key = {"workspace_id": row["workspace_id"],
               "platform": row["platform"],
               "external_account_id": row["external_account_id"]}
        # Before claiming, clear any abandoned claim on the same account:
        # an account moved between workspaces (support hand-over, a review
        # test account) is otherwise claimed twice and routes nowhere.
        await prune_stale_claims(db, workspace_id, row["external_account_id"])
        await db[CHANNEL_ACCOUNTS].update_one(
            key,
            {"$set": {**row, "updated_at": now()},
             "$setOnInsert": {"connected_at": now()}},
            upsert=True,
        )
        linked.append(key)

    # Subscribe each distinct Page once, after the rows are stored. A Page can be backed
    # by several connections (Facebook through one provider, Instagram through another)
    # and only some of their tokens carry the messaging permissions, so every token is
    # tried and the first one Meta accepts is the one the channel keeps.
    tokens_by_page: dict[str, list[str]] = {}
    shown_pages = {str(row.get("page_id") or "") for _c, row in selected}
    # The connections the inbox actually shows, including one standing in for a
    # platform whose accounts were all swapped out (see inbox_rows).
    providing = {id(c) for c, _row in selected}
    for conn in conns:
        if _workspace_of(conn) != workspace_id or not (
                visible_rows(conn, workspace_id) or id(conn) in providing):
            continue
        page_id = str(conn.get("page_id") or "")
        if page_id not in shown_pages:
            continue
        token = conn.get("page_access_token") or ""
        if page_id and token and token not in tokens_by_page.setdefault(page_id, []):
            tokens_by_page[page_id].append(token)

    subscriptions: list[dict] = []
    for page_id, tokens in tokens_by_page.items():
        ok, err, page_token = False, "", ""
        for token in tokens:
            candidate = await resolve_page_token(page_id, token)
            ok, err = await subscribe_page_to_app(page_id, candidate)
            page_token = candidate
            if ok:
                break
            scopes = await granted_scopes(candidate)
            err = f"{err} [token carries: {', '.join(scopes) or 'unknown'}; {await token_report(candidate)}]"
        # Store the Page's own token: replies are Page-scoped too, so a user token
        # here fails every send with the same (#210).
        await db[CHANNEL_ACCOUNTS].update_many(
            {"workspace_id": workspace_id, "page_id": page_id},
            {"$set": {"access_token": page_token, "updated_at": now()}},
        )
        subscriptions.append({"page_id": page_id, "subscribed": ok, "error": err})
        await db[CHANNEL_ACCOUNTS].update_many(
            {"workspace_id": workspace_id, "page_id": page_id},
            {"$set": {"subscription": {"ok": ok, "error": err[:300], "checked_at": now()}}},
        )
        if not ok:
            print(f"[Inbox] could not subscribe page {page_id}: {err}", flush=True)

    # The inbox mirrors Connected Accounts: an Instagram/Facebook account this
    # workspace no longer connects there leaves the inbox too, instead of sitting on
    # as "connected" with a dead token and an unsubscribed Page.
    keep = {(k["platform"], k["external_account_id"]) for k in linked}
    removed = 0
    for row in await db[CHANNEL_ACCOUNTS].find({"workspace_id": workspace_id}).to_list(200):
        if row.get("platform") not in ("instagram", "facebook"):
            continue      # WhatsApp is connected in the inbox itself, not Connected Accounts
        if (row.get("platform"), row.get("external_account_id")) not in keep:
            await db[CHANNEL_ACCOUNTS].delete_one({"_id": row["_id"]})
            removed += 1
    if removed:
        print(f"[Inbox] {workspace_id}: removed {removed} channel(s) no longer in Connected Accounts", flush=True)

    if not linked:
        print(f"[Inbox] linked nothing for {workspace_id!r}: "
              f"{len(conns)} connection(s) considered, "
              f"{len(skipped)} in other workspaces {sorted(set(skipped))[:5]}", flush=True)
    # Returned, not stashed on the module: a global would be shared across
    # requests and hand one workspace's page ids to the next caller.
    return {"linked": linked, "subscriptions": subscriptions, "removed": removed}


async def in_sync_with_connections(db, workspace_id: str) -> bool:
    """Whether the inbox's Instagram/Facebook channels are exactly what Connected
    Accounts has for this workspace. Reads only our own records — no Meta calls — so
    it can run on every inbox load and trigger a full link only when they differ."""
    conns = await db[SOCIAL_CONNECTIONS].find(
        {"connection_status": "active", "platform": {"$in": ["instagram", "facebook"]}}).to_list(200)
    expected = {(r["platform"], r["external_account_id"]) for _c, r in inbox_rows(conns, workspace_id)}
    have = {(r.get("platform"), r.get("external_account_id"))
            for r in await db[CHANNEL_ACCOUNTS].find({"workspace_id": workspace_id}).to_list(200)
            if r.get("platform") in ("instagram", "facebook")}
    return expected == have


async def resolve_page_token(page_id: str, token: str) -> str:
    """The Page's OWN access token, given whatever token we have stored.

    Connections do not all store the same thing under page_access_token: some
    paths save a USER token, and Meta answers "(#210) A page access token is
    required" to anything Page-scoped. Asking the Page for its own token works
    whichever kind we started with, and the answer is what both subscribing and
    replying need.
    """
    import httpx

    from app.core.config import settings

    if not (page_id and token):
        return token

    version = getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0"
    url = f"https://graph.facebook.com/{version}/{page_id}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(url, params={"fields": "access_token",
                                              "access_token": token})
        if r.status_code < 400:
            return r.json().get("access_token") or token
    except Exception as e:
        print(f"[Inbox] could not resolve a page token for {page_id}: {e}", flush=True)
    return token


def subscription_issue(error: str, page_name: str = "") -> dict:
    """What a refused Page subscription means for the owner, and what to do about it."""
    low = (error or "").lower()
    page = page_name or "this Page"
    # (#210) on a Page means the login could not get that Page's own token: it has no
    # role on the Page, the same fix as missing admin control.
    if "administrative permission" in low or "two factor" in low or "(#210)" in low:
        return {"code": "not_page_admin", "message": (
            f"The Facebook account used to connect doesn't have full control of {page}, so Meta "
            "won't deliver its messages. Ask the Page's owner to open Meta Business Settings → "
            "Accounts → Pages → the Page, and give your Facebook account Full control (turn on "
            "two-factor authentication if Meta asks). Then click Reconnect here.")}
    if "pages_manage_metadata" in low:
        return {"code": "missing_permission", "message": (
            f"Meta didn't give Uri permission to manage {page}'s messages. Click Reconnect: Uri "
            "will ask Meta for it again, so leave it switched on. If this message comes back "
            "after that, the permission is still waiting on Meta's approval for Uri — contact "
            "support.")}
    if "pages_messaging" in low or "pages_manage_metadata" in low or "permission" in low:
        return {"code": "missing_permission", "message": (
            f"This connection of {page} was made without the permissions needed to receive messages. "
            "Click Reconnect here and leave every permission switched on when Meta asks.")}
    return {"code": "subscription_failed", "message": (
        f"Meta wouldn't start sending {page}'s messages to Uri. Click Reconnect here; if it keeps "
        "failing, contact support.")} if error else {}


async def _debug_token(token: str) -> dict:
    """What Meta's debug_token says about a token; {} when it can't be read."""
    import httpx

    from app.core.config import settings

    app_token = f"{settings.META_APP_ID}|{settings.META_APP_SECRET}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get("https://graph.facebook.com/debug_token",
                                 params={"input_token": token, "access_token": app_token})
        return r.json().get("data") or {}
    except Exception:
        return {}


async def granted_scopes(token: str) -> list[str]:
    """The permissions Meta says this token actually carries; [] when it can't be read."""
    return sorted((await _debug_token(token)).get("scopes") or [])


async def token_report(token: str) -> str:
    """What a refused token is: its kind, who it was issued to, and which Pages each
    Page-scoped permission was granted for (Meta lets a user grant a permission to some
    Pages and not others, which looks identical to "granted" in the plain scope list)."""
    data = await _debug_token(token)
    granular = ", ".join(
        f"{g.get('scope')}→{'/'.join(g.get('target_ids') or ['all'])}"
        for g in data.get("granular_scopes") or []
        if g.get("scope") in ("pages_manage_metadata", "pages_messaging", "pages_show_list"))
    return (f"type={data.get('type') or '?'}, user={data.get('user_id') or data.get('profile_id') or '?'}"
            f"{', granted per Page: ' + granular if granular else ''}")


async def page_view(page_id: str, page_token: str) -> dict:
    """What Meta itself reports for a Page: the app's subscribed fields and the Instagram
    account it believes is linked. Answers "is Meta sending us this Page's messages" with
    Meta's own record instead of our own."""
    import httpx

    from app.core.config import settings

    version = getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0"
    base = f"https://graph.facebook.com/{version}/{page_id}"
    out: dict = {}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            subs = (await client.get(f"{base}/subscribed_apps", params={"access_token": page_token})).json()
            ig = (await client.get(base, params={
                "fields": "instagram_business_account{id,username}", "access_token": page_token})).json()
    except Exception as e:
        return {"error": str(e)[:200]}
    out["subscribed_apps"] = [{"app": a.get("name") or a.get("id"), "fields": a.get("subscribed_fields", [])}
                              for a in subs.get("data") or []]
    if subs.get("error"):
        out["subscribed_error"] = (subs["error"].get("message") or "")[:200]
    out["instagram_business_account"] = ig.get("instagram_business_account")
    if ig.get("error"):
        out["instagram_error"] = (ig["error"].get("message") or "")[:200]
    return out


async def subscribe_page_to_app(page_id: str, access_token: str) -> tuple[bool, str]:
    """Subscribe the Page to this app so Meta actually delivers its events.

    Ticking fields in the App Dashboard is NOT enough: that configures which
    fields the app may receive, while this says the Page consents to sending
    them. Miss it and everything looks correctly configured and nothing arrives.

    Meta rejects the WHOLE call if any one field needs a permission the token
    lacks, so a missing pages_messaging would also cost us comments. Falling back
    to the fields that do work means half a working inbox instead of none, and
    the returned message still names what was dropped.
    """
    import httpx

    from app.core.config import settings

    version = getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0"
    url = f"https://graph.facebook.com/{version}/{page_id}/subscribed_apps"

    async def attempt(fields: str) -> tuple[bool, str]:
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    url, data={"subscribed_fields": fields, "access_token": access_token})
        except Exception as e:
            return False, str(e)[:200]
        if r.status_code >= 400:
            try:
                return False, (r.json().get("error") or {}).get("message", "")[:300]
            except ValueError:
                return False, r.text[:300]
        return True, ""

    full = "messages,messaging_postbacks,message_reactions,feed"
    ok, err = await attempt(full)
    if ok:
        return True, ""

    # Each field group needs its own permission: the messaging fields need pages_messaging,
    # `feed` (comments) needs pages_manage_metadata, which Meta only grants users with a role
    # on the app until it is approved. DMs are the core of the inbox, so a token lacking
    # pages_manage_metadata still gets them rather than nothing.
    if "(#200)" in err or "pages_messaging" in err or "pages_manage_metadata" in err:
        ok_dm, err_dm = await attempt("messages,messaging_postbacks,message_reactions")
        if ok_dm:
            return True, ("DMs only — the token lacks pages_manage_metadata, so comments "
                          "will not be delivered until that permission is granted")
        ok_feed, err_feed = await attempt("feed")
        if ok_feed:
            return True, ("comments only — the token lacks pages_messaging, so DMs "
                          "will not be delivered until that scope is granted")
        return False, f"{err} | messages-only also failed: {err_dm} | feed-only also failed: {err_feed}"

    return False, err
async def fetch_contact_name(external_user_id: str, access_token: str) -> str:
    """The sender's name, which the DM webhook does not include.

    Instagram sends only a scoped user id, so an inbox built purely from webhook
    payloads shows every customer as "Unknown contact". Best effort: a failure
    here leaves the name blank rather than holding up the message.
    """
    import httpx

    from app.core.config import settings

    if not (external_user_id and access_token):
        return ""

    version = getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0"
    url = f"https://graph.facebook.com/{version}/{external_user_id}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url, params={"fields": "name,username",
                                              "access_token": access_token})
        if r.status_code < 400:
            body = r.json()
            return body.get("name") or body.get("username") or ""
        print(f"[Inbox] could not fetch a name for {external_user_id}: "
              f"{r.status_code}", flush=True)
    except Exception as e:
        print(f"[Inbox] could not fetch a name for {external_user_id}: {e}", flush=True)
    return ""


async def account_for_event(db, external_account_id: str) -> Optional[dict]:
    """The channel account a webhook belongs to, or None if it is ambiguous.

    Meta tells us which ACCOUNT an event is for, never which workspace. If two
    workspaces have registered the same Page, picking either one delivers a real
    customer's message into somebody else's inbox — so this refuses instead, and
    says so loudly. Dropping a message is recoverable from the raw event store;
    leaking one to the wrong tenant is not.
    """
    if not external_account_id:
        return None

    rows = await db[CHANNEL_ACCOUNTS].find(
        {"external_account_id": str(external_account_id)}).to_list(5)
    if not rows:
        return None
    if len(rows) > 1:
        workspaces = sorted({str(r.get("workspace_id")) for r in rows})
        if len(workspaces) > 1:
            print(f"[Inbox] REFUSING to route account {external_account_id}: "
                  f"claimed by {len(workspaces)} workspaces {workspaces}", flush=True)
            return None
    return rows[0]


# ── Replacing an inbox account ───────────────────────────────────────────────
# Connecting another Instagram/Facebook account from the inbox can swap out the one it
# shows. The inbox mirrors Connected Accounts, so the swap is recorded on the old
# connection (see visible_rows) and publishing keeps using it.

REPLACE_PENDING = "inbox_replace_pending"
REPLACE_WINDOW_MINUTES = 30


def _naive_utc(value: Any) -> Optional[datetime]:
    try:
        t = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t


def _touched_since(conn: dict, since: datetime) -> bool:
    return any((t := _naive_utc(conn.get(k))) is not None and t >= since
               for k in ("updated_at", "connected_at"))


async def _workspace_connections(db, workspace_id: str) -> list[dict]:
    conns = await db[SOCIAL_CONNECTIONS].find(
        {"connection_status": "active", "platform": {"$in": ["instagram", "facebook"]}}).to_list(200)
    return [c for c in conns if _workspace_of(c) == workspace_id]


async def begin_replace(db, workspace_id: str, platform: str) -> list[str]:
    """Remember which accounts the inbox shows for `platform` before the person connects
    another. Returns their names, for the confirmation."""
    rows = await db[CHANNEL_ACCOUNTS].find(
        {"workspace_id": workspace_id, "platform": platform}).to_list(50)
    await db[REPLACE_PENDING].update_one(
        {"workspace_id": workspace_id},
        {"$set": {"platform": platform, "existing": [str(r["external_account_id"]) for r in rows],
                  "at": now()}},
        upsert=True)
    return [r.get("name") or "" for r in rows]


async def finish_replace(db, user_id: str, workspace_id: str, platform: str) -> dict:
    """After a new account was connected: the inbox shows it instead of the accounts it
    showed before. Reconnecting an account it already showed changes nothing."""
    pending = await db[REPLACE_PENDING].find_one_and_delete({"workspace_id": workspace_id})
    began = _naive_utc(pending.get("at")) if pending else None
    if (not pending or pending.get("platform") != platform or not began
            or _naive_utc(now()) - began > timedelta(minutes=REPLACE_WINDOW_MINUTES)):
        return {"replaced": []}

    existing = set(pending.get("existing") or [])
    conns = await _workspace_connections(db, workspace_id)
    for c in conns:     # connected again during this flow, so shown again
        if platform in (c.get("inbox_hidden") or []) and _touched_since(c, began):
            await db[SOCIAL_CONNECTIONS].update_one({"_id": c["_id"]}, {"$pull": {"inbox_hidden": platform}})
            c["inbox_hidden"] = [p for p in c["inbox_hidden"] if p != platform]

    def shown(c: dict) -> list[dict]:
        return [r for r in visible_rows(c, workspace_id) if r["platform"] == platform]

    if not {r["external_account_id"] for c in conns for r in shown(c)} - existing:
        return {"replaced": []}

    replaced: list[str] = []
    for c in conns:
        rows = shown(c)
        if rows and all(r["external_account_id"] in existing for r in rows):
            await db[SOCIAL_CONNECTIONS].update_one({"_id": c["_id"]}, {"$addToSet": {"inbox_hidden": platform}})
            replaced += [r.get("name") or "" for r in rows]
    await link_workspace_channels(db, user_id, workspace_id)
    return {"replaced": replaced}
