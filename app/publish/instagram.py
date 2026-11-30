"""Instagram API with Instagram Login: publish a Reel (with the video's own music).

Docs: https://developers.facebook.com/docs/instagram-platform/content-publishing
"""
from __future__ import annotations

import logging
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from .. import store
from ..config import settings

log = logging.getLogger(__name__)

# basic + publish to post; insights for the dashboard's numbers; comments for replies
SCOPES = ("instagram_business_basic,instagram_business_content_publish,"
          "instagram_business_manage_insights,instagram_business_manage_comments")
CONTAINER_ATTEMPTS = 3  # fresh upload containers to try when Instagram's processing errors out


def graph() -> str:
    return f"https://graph.instagram.com/{settings.graph_version}"


def redirect_uri() -> str:
    return f"{settings.public_base_url}/oauth/instagram/callback"


def authorize_url(state: str, login: bool = False) -> str:
    q = {
        "client_id": settings.instagram_app_id,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": "instagram_business_basic" if login else SCOPES,
        "state": state,
    }
    if not login:  # connecting: ask which account, rather than taking whichever this browser is signed in to
        q["force_reauth"] = "true"
    return f"https://www.instagram.com/oauth/authorize?{urlencode(q)}"


def _ok(r: httpx.Response, what: str) -> dict:
    """The JSON body, or an error naming the step. Not raise_for_status(): its message carries the
    request URL, and these URLs carry the access token or the app secret."""
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram {what} failed (HTTP {r.status_code}): {r.text[:300]}")
    return r.json()


def _save(token: str, expires_in: int, user_id: str | None = None, permissions: list | None = None) -> dict:
    old = store.get_tokens("instagram") or {}
    data = {
        "access_token": token,
        "user_id": user_id or old.get("user_id"),
        "permissions": permissions if permissions is not None else old.get("permissions"),
        "expires_at": int(time.time()) + int(expires_in),
    }
    store.set_tokens("instagram", data)
    return data


def exchange_code(code: str) -> dict:
    r = httpx.post(
        "https://api.instagram.com/oauth/access_token",
        data={
            "client_id": settings.instagram_app_id,
            "client_secret": settings.instagram_app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri(),
            "code": code,
        },
        timeout=30,
    )
    short = _ok(r, "code exchange")
    r = httpx.get(
        "https://graph.instagram.com/access_token",
        params={
            "grant_type": "ig_exchange_token",
            "client_secret": settings.instagram_app_secret,
            "access_token": short["access_token"],
        },
        timeout=30,
    )
    long = _ok(r, "long-lived token exchange")
    perms = short.get("permissions")
    if isinstance(perms, str):
        perms = perms.split(",")
    return _save(long["access_token"], long.get("expires_in", 5184000), str(short["user_id"]), perms or [])


def refresh_if_needed(force: bool = False) -> None:
    """Long-lived tokens last 60 days; refresh when under 20 days remain."""
    tok = store.get_tokens("instagram")
    if not tok:
        return
    if force or tok["expires_at"] - time.time() < 20 * 86400:
        r = httpx.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": tok["access_token"]},
            timeout=30,
        )
        d = _ok(r, "token refresh")
        _save(d["access_token"], d.get("expires_in", 5184000))


def publish_reel(video_url: str, caption: str, cover_url: str | None = None) -> dict:
    tok = store.get_tokens("instagram")
    if not tok:
        raise RuntimeError("Instagram not connected: visit /oauth/instagram/start")
    token, uid = tok["access_token"], tok["user_id"]
    params = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "access_token": token,
    }
    if cover_url:
        params["cover_url"] = cover_url

    errors = []
    for attempt in range(1, CONTAINER_ATTEMPTS + 1):
        r = httpx.post(f"{graph()}/{uid}/media", data=params, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"Instagram container error: {r.text}")
        container = r.json()["id"]

        status = None
        for _ in range(60):  # up to ~5 minutes
            time.sleep(5)
            s = httpx.get(f"{graph()}/{container}", params={"fields": "status_code,status", "access_token": token}, timeout=30)
            status = s.json().get("status_code")
            if status in ("FINISHED", "ERROR", "EXPIRED"):
                break
        if status == "FINISHED":
            break
        errors.append(f"attempt {attempt}: {status}: {s.text}")
        # a bare ERROR is usually Instagram failing to fetch or transcode this time; a new container often works
        if status != "ERROR" or attempt == CONTAINER_ATTEMPTS:
            raise RuntimeError("Instagram processing failed. " + " | ".join(errors))
        log.warning("Instagram container %s ended with ERROR (attempt %d), retrying", container, attempt)
        time.sleep(30 * attempt)

    r = httpx.post(f"{graph()}/{uid}/media_publish", data={"creation_id": container, "access_token": token}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram publish error: {r.text}")
    media_id = r.json()["id"]
    out = {"media_id": media_id}
    try:
        out["url"] = media_info(media_id).get("permalink")
    except Exception:  # the post went out; a missing link isn't worth failing over
        pass
    return out


def _wait(container: str, token: str, tries: int = 24) -> None:
    """Wait for a container to finish processing (images take seconds)."""
    status, s = None, None
    for _ in range(tries):
        time.sleep(5)
        s = httpx.get(f"{graph()}/{container}", params={"fields": "status_code,status", "access_token": token}, timeout=30)
        status = s.json().get("status_code")
        if status in ("FINISHED", "ERROR", "EXPIRED"):
            break
    if status != "FINISHED":
        raise RuntimeError(f"Instagram processing failed: {status}: {s.text if s is not None else ''}"[:400])


FETCH_FAILED = (2207003, 2207052)  # Instagram timed out or failed fetching our media; usually fine on a retry


class ContainerError(RuntimeError):
    """Instagram refused to make a container; `error` is its error object, when it sent one."""

    def __init__(self, msg: str, error: dict | None = None):
        super().__init__(msg)
        self.error = error or {}


BAD_TAG = 2207018  # "Cannot load user with a private profile or invalid username"


def refused_users(e: Exception) -> set[str]:
    """The usernames Instagram names as untaggable (private or not found), lowercased."""
    err = getattr(e, "error", {}) or {}
    msg = err.get("error_user_msg") or ""
    if err.get("error_subcode") != BAD_TAG or ":" not in msg:
        return set()
    names = msg.rsplit(":", 1)[1].replace(",", " ").split()
    return {n.strip(" .@").lower() for n in names if n.strip(" .@")}


def _create(params: dict, tries: int = 3) -> str:
    tok = store.get_tokens("instagram")
    if not tok:
        raise RuntimeError("Instagram not connected: visit /oauth/instagram/start")
    for attempt in range(1, tries + 1):
        r = httpx.post(f"{graph()}/{tok['user_id']}/media", data={**params, "access_token": tok["access_token"]}, timeout=90)
        if r.status_code < 400:
            return r.json()["id"]
        err = r.json().get("error", {}) if r.headers.get("content-type", "").startswith("application/json") else {}
        sub = err.get("error_subcode")
        if sub not in FETCH_FAILED or attempt == tries:
            raise ContainerError(f"Instagram container error: {r.text[:400]}", err)
        log.warning("Instagram couldn't fetch %s (attempt %d): %s", params.get("image_url") or params.get("video_url"), attempt, r.text[:200])
        time.sleep(10 * attempt)


def _publish_container(container: str) -> dict:
    tok = store.get_tokens("instagram")
    _wait(container, tok["access_token"])
    r = httpx.post(f"{graph()}/{tok['user_id']}/media_publish",
                   data={"creation_id": container, "access_token": tok["access_token"]}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram publish error: {r.text[:400]}")
    media_id = r.json()["id"]
    out = {"media_id": media_id}
    try:
        out["url"] = media_info(media_id).get("permalink")
    except Exception:
        pass
    return out


def publish_story(image_url: str) -> dict:
    """A 9:16 image story (the API can't add stickers or links to stories)."""
    return _publish_container(_create({"media_type": "STORIES", "image_url": image_url}))


def publish_carousel(image_urls: list[str], caption: str) -> dict:
    """An image carousel post (2-10 JPEGs)."""
    children = []
    for u in image_urls:  # one at a time, spaced out: ten fetches at once is what Instagram trips over
        children.append(_create({"image_url": u, "is_carousel_item": "true"}))
        time.sleep(2)
    tok = store.get_tokens("instagram")
    for c in children:
        _wait(c, tok["access_token"])
    return _publish_container(_create({"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}))


def publish_tagged(slides: list[tuple[str, list[dict]]], caption: str) -> dict:
    """A single image (one slide) or a carousel (2-10), each image carrying user tags:
    [{"username": ..., "x": 0-1, "y": 0-1}], at most 20 an image. A tag Instagram refuses (a
    private or unknown account) is dropped and the image tried again with the others; if the tags
    are refused for any other reason the image goes up without them. `untagged_users` lists
    everyone left untagged, `untagged` the images that went up with no tags at all."""
    untagged, dropped = [], []

    def make(url, tags, extra):
        tags = list(tags[:20])
        while tags:
            try:
                return _create({"image_url": url, **extra, "user_tags": json.dumps(tags)})
            except RuntimeError as e:
                bad = refused_users(e)
                keep = [t for t in tags if t["username"].lower() not in bad]
                if bad and len(keep) < len(tags):
                    log.warning("Instagram can't tag %s on %s; trying without", ", ".join(sorted(bad)), url)
                    dropped.extend(t["username"] for t in tags if t["username"].lower() in bad)
                    tags = keep
                    continue
                log.warning("Instagram refused the tags on %s: %s", url, e)
                dropped.extend(t["username"] for t in tags)
                untagged.append(url)
                break
        return _create({"image_url": url, **extra})

    if len(slides) == 1:
        url, tags = slides[0]
        out = _publish_container(make(url, tags, {"caption": caption}))
    else:
        children = []
        for url, tags in slides[:10]:
            children.append(make(url, tags, {"is_carousel_item": "true"}))
            time.sleep(2)
        tok = store.get_tokens("instagram")
        for c in children:
            _wait(c, tok["access_token"])
        out = _publish_container(_create({"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}))
    return {**out, "untagged": [u for u, _ in slides if u in untagged], "untagged_users": dropped}


def _get(path: str, fields: str) -> dict:
    tok = store.get_tokens("instagram")
    if not tok:
        raise RuntimeError("Instagram not connected: visit /oauth/instagram/start")
    r = httpx.get(f"{graph()}/{path}", params={"fields": fields, "access_token": tok["access_token"]}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram API error: {r.text[:300]}")
    return r.json()


def account() -> dict:
    """The account the stored token posts to."""
    return _get("me", "user_id,username,account_type")


def followers() -> int:
    """The connected account's follower count (the API never says who followed)."""
    return int(_get("me", "followers_count")["followers_count"])


def media_info(media_id: str) -> dict:
    return _get(media_id, "permalink,username,timestamp,media_type,media_product_type")


def configured() -> bool:
    return settings.instagram_enabled


def publish(video: Path, spec, job: dict) -> dict:
    # Instagram fetches the file itself from our public /media URL
    return publish_reel(job["video_url"], spec.full_caption(), job.get("cover_url"))


def metrics(media_id: str) -> dict:
    """Counts for one Reel. Likes and comments need only the basic permission; the rest come from
    insights, which need instagram_business_manage_insights (reconnect to grant it)."""
    out = {}
    base = _get(media_id, "like_count,comments_count")
    out["likes"], out["comments"] = base.get("like_count"), base.get("comments_count")
    tok = store.get_tokens("instagram")
    r = httpx.get(f"{graph()}/{media_id}/insights", timeout=30, params={
        "metric": "views,reach,saved,shares,total_interactions,ig_reels_avg_watch_time",
        "access_token": tok["access_token"]})
    if r.status_code >= 400:
        out["error"] = f"insights unavailable: {r.text[:160]}"
        return out
    names = {"views": "views", "reach": "reach", "saved": "saves", "shares": "shares",
             "total_interactions": "interactions", "ig_reels_avg_watch_time": "avg_watch_s"}
    for m in r.json().get("data", []):
        v = (m.get("values") or [{}])[0].get("value", m.get("total_value", {}).get("value"))
        if m.get("name") in names and v is not None:
            out[names[m["name"]]] = v / 1000 if m["name"] == "ig_reels_avg_watch_time" else v  # ms → s
    return out


def login_identity(code: str) -> str:
    """Sign-in: who approved? Returns the Instagram account ID without touching the posting token."""
    r = httpx.post("https://api.instagram.com/oauth/access_token", timeout=30, data={
        "client_id": settings.instagram_app_id, "client_secret": settings.instagram_app_secret,
        "grant_type": "authorization_code", "redirect_uri": redirect_uri(), "code": code})
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram sign-in failed: {r.text[:200]}")
    return str(r.json()["user_id"])


def connected_identity() -> str | None:
    tok = store.get_tokens("instagram")
    return str(tok["user_id"]) if tok and tok.get("user_id") else None


def comments(media_id: str, limit: int = 200) -> list[dict]:
    """Comments on a post, oldest first: {id, user, uid, text, at, likes}. Needs instagram_business_manage_comments."""
    tok = store.get_tokens("instagram")
    url, params, out = f"{graph()}/{media_id}/comments", {
        "fields": "id,text,username,from,timestamp,like_count", "limit": 50, "access_token": tok["access_token"]}, []
    while url and len(out) < limit:
        r = httpx.get(url, params=params, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"Instagram comments unavailable: {r.text[:200]}")
        d = r.json()
        # `username` can come back empty for other people's comments; `from` carries it (and the
        # commenter's id, so votes still count one per person when no name is given)
        out += [{"id": c["id"], "user": c.get("username") or (c.get("from") or {}).get("username", ""),
                 "uid": str((c.get("from") or {}).get("id", "")), "text": c.get("text", ""), "at": c.get("timestamp", ""),
                 "likes": int(c.get("like_count") or 0)}
                for c in d.get("data", [])]
        url, params = d.get("paging", {}).get("next"), None
    return sorted(out, key=lambda c: c["at"])


def reply(comment_id: str, message: str) -> str:
    tok = store.get_tokens("instagram")
    r = httpx.post(f"{graph()}/{comment_id}/replies", data={"message": message, "access_token": tok["access_token"]}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram reply failed: {r.text[:200]}")
    return r.json().get("id", "")


def comment(media_id: str, message: str) -> str:
    """A top-level comment on a post, as the account."""
    tok = store.get_tokens("instagram")
    r = httpx.post(f"{graph()}/{media_id}/comments", data={"message": message, "access_token": tok["access_token"]}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram comment failed: {r.text[:200]}")
    return r.json().get("id", "")


def own_name() -> str:
    try:
        return account().get("username", "")
    except Exception:
        return ""
