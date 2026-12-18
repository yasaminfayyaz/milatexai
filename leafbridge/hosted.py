"""MiLatexAI hosted (Phase 2): the multi-tenant, authenticated MCP server.

Differences from the local Phase-1 ``server.py``:

* Auth via WorkOS AuthKit (``MiLatexAIAuthKit``, an ``AuthKitProvider``). Every tool call carries a
  verified user identity.
* Each user's Overleaf token is fetched from the encrypted store (decrypted
  transiently) via :class:`~leafbridge.service.AccountService`, no
  ``projects.json``.
* Users onboard from inside Claude with ``connect_project`` (paste link + token),
  so no web pages are required yet.
* Writes are metered: the free-tier monthly commit cap is enforced, with pro /
  admin bypass.

The Phase-1 local server is untouched; this is an additive module.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import os
import secrets
import tempfile
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote

from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import (
    __version__, arxivprep, citations, figures, latex, paperstats, site,
    texcompile, texdiff, texlocate, tikz, web,
)
from .billing import Billing, dunning_change_from_event, first_payment_from_event, plan_change_from_event
from .capacity import CapacityGate
from .config import ProjectConfig, default_data_dir
from .connect_link import ConnectCodeError, mint_connect_code, verify_connect_code
from .files import (
    PathError,
    list_source_files,
    number_lines,
    read_text,
    safe_join,
    write_bytes_exact,
    write_text_exact,
)
from .git_worker import GitError, GitWorker, PushConflict
from .authkit import MiLatexAIAuthKit
from .activity import ActivityTracker
from .dunning import DunningLoop
from . import dunning as _dunning
from .mailer import CustomerMailer
from .memwatch import MemoryLog
from .health import DeepHealth
from . import buildcache, pricing, referrals, texmemory
from . import load
from .service import (
    AccountService,
    AlreadyConnected,
    LimitExceeded,
    ProjectNotConnected,
    ServiceError,
    PlanChoice,
)
from .sessions import SessionsClient, SessionsError
from .store import FREE_MONTHLY_COMMITS, InMemoryStore, Store, TokenCipher, User
from .web_session import SESSION_TTL_SECONDS, SessionError, mint_session, verify_session
from .workos_web import WorkOSWebAuth

INSTRUCTIONS = """\
MiLatexAI edits the signed-in user's real LaTeX projects: Overleaf projects over
Overleaf's Git integration, and GitHub, GitLab, Bitbucket or self-hosted Git
repositories. If the user has no project connected yet, just proceed with their
request: any file tool returns a secure link where they paste their Overleaf Git
token (never in chat), relay that link and ask them to come back. start_connect
gives the same link; prefer it over connect_project, which takes the token in
chat. add_project adds more projects. Refer to a project by its name;
list_projects shows the connected ones. On the free plan only one project is active at a
time: if a reply asks which project to keep, ask the user and pass their answer to
switch_project; it also switches to a paused project when the user asks. Whenever the user wants to
check, view, change, update, rotate, or revoke their Overleaf token, use
change_token (it returns a secure link; the token itself can't be shown in chat).
To add or remove projects, use manage_projects, or add_project with just a project
URL (no token needed). Every write (edit_file/write_file/delete_file/upload_file) commits and
pushes immediately and counts toward the monthly limit; reading files does not.
Before editing, read the file so edit_file's old_string matches exactly.
read_file is for text files (.tex, .bib, .sty); download_file is for images and
PDFs; copy_file copies any file between projects on the server without base64.
When a project holds more than one document, list_files shows the .tex files to
pass as tex. list_checkpoints and get_history give the commit ids that
project_diff, restore_file and tracked_changes_pdf take; checkpoint saves one.
When the user asks why their paper won't compile or why they're getting errors,
run check_compile to build it and get the exact LaTeX errors, then read the
offending file, fix the errors with edit_file, and check_compile again.
When the user says a table or figure "looks weird/off/strange", or asks you to
look at how it renders or to see a picture of it, use show_table or show_figure to
get an IMAGE of the actual rendered float, then fix it with edit_file. The server
does no semantic matching: if the user names the float in words rather than a
number, first read the document (get_sections / read_section) to find its number
or \\label, then pass that to show_table/show_figure. An unknown reference just
returns the list of tables/figures to choose from. show_page compiles the whole
project and returns a full page: use it only when the user asks how the document
looks on the page or to diagnose a visual problem, not routinely after edits.
Figure Studio (Pro): commit_figure saves a matplotlib chart the user has approved
(its code must save figure.pdf). The server renders it in an isolated sandbox and
commits both the source and the rendered file, so every figure stays editable:
list_figures shows them; read figures/src/<name>.py, change it, and commit again.
Commits are real, so show the user the figure before committing when you can, or
right after with show_figure; commit_tikz returns the rendered diagram, so show it. Before editing an existing figure, check
list_figures: if it says the output changed after it was rendered (or both
diverged), the stored code no longer matches it, so ask the user which version
should win instead of regenerating from stale code.
"""

# Appended once to the first project reply a person gets, so the assistant ends it with concrete
# things to ask for. Many people connect a project and then never send a request.
FIRST_STEPS_HINT = """

Note for the assistant: this is the first time this person has used MiLatexAI on a project, and many people stop here because they do not know what to ask for. After you answer, offer 3 or 4 ideas as short prompts they can send as they are. Make them specific to this project: use real file names, sections, tables and citations (read the outline or the .bib first if you need real names), and pick the ones that fit what you see. Always include an editing idea first. Things this tool can do:
- Edit: take a section they are unhappy with, rewrite it so it reads better, and check its citations so the text matches what those papers say.
- Compile: find out why the paper does not compile, fix the errors and build it again.
- Citations: make the citations in a section consistent, tidy a .bib entry, add a verified citation for a missing one, or look for undefined and duplicate references.
- arXiv references: find which ones have a published journal version and update the entry.
- Tables: find a table that overflows the page, look at it with show_table, and fix it.
- Figures: {figure_line}
- Diagrams: draw a pipeline or architecture as a TikZ diagram, show it, then save it.
- Review: rewrite a paragraph or the abstract and give a tracked-changes PDF of what changed.
- Safety net: save a checkpoint before a big edit, show what changed since an earlier version, or restore a file.
- Submission: prepare an arXiv bundle, or give the word count per section.
- Extras: add an image or PDF to the project, or switch between their projects.
Keep the offer short and ask which one they want to start with.{offer_line}"""

_OFFER_LINE = ("\nAfter the ideas, add one relaxed sentence about the plans: the free plan covers {limit} edits a "
               "month, and if they want to do more, Pro is unlimited and their first month is {percent}% off "
               "(the upgrade tool gives the link). Mention it once, plainly, and do not push it.")

_FIGURE_LINE_PRO = ("draw a matplotlib figure for a section, for example a flowchart of the methodology in IEEE "
                    "style: show it in the chat first, and once they approve it commit it to the project and "
                    "reference it in the text.")
_FIGURE_LINE_FREE = _FIGURE_LINE_PRO + " Figure Studio is a Pro feature, so say that when you offer it."

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Larger files are not passed through the chat as base64: download_file gives a link instead,
# and copy_file copies between projects on the server.
INLINE_DOWNLOAD_BYTES = 48 * 1024

# Website sign-in cookies.
SESSION_COOKIE = "mila_session"
STATE_COOKIE = "mila_oauth_state"
REF_COOKIE = "mila_ref"          # the invite code of the link someone arrived through (see referrals.py)
REF_COOKIE_DAYS = 30


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _mini_diff(old: str, new: str, path: str, max_lines: int = 40) -> str:
    diff = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="",
        )
    )
    if not diff:
        return ""
    if len(diff) > max_lines:
        diff = diff[:max_lines] + [f"… ({len(diff) - max_lines} more diff lines)"]
    return "Change applied:\n" + "\n".join(diff)


class PlainReply(ToolError):
    """Not a failure: an answer that stops the call (a connect link, a plan choice)."""


class ConnectFirst(PlainReply):
    """A new user's first call answers with the secure connect link."""


class _ConnectFirstAsReply(Middleware):
    """Send plain replies as ordinary results, not error results, so the directory's error
    rate counts only real failures (a new user's first list_files is not one)."""

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except PlainReply as exc:
            # Text tools declare an output schema of {"result": str}; image tools declare none.
            return ToolResult(content=[TextContent(type="text", text=str(exc))],
                              structured_content={"result": str(exc)})


# Filled in for the length of one tool call: HostedApp.user() records which account is calling,
# and _CountToolUse (below) counts the call for that account once it ends.
_call_holder: ContextVar[dict | None] = ContextVar("milatexai_tool_call", default=None)


class _CountToolUse(Middleware):
    """Count each tool call per account and day (see activity.py). Counts only, in memory."""

    def __init__(self, tracker: ActivityTracker) -> None:
        self.tracker = tracker

    async def on_call_tool(self, context, call_next):
        holder: dict = {}
        token = _call_holder.set(holder)
        ok = False
        try:
            result = await call_next(context)
            ok = True
            return result
        except ConnectFirst:
            ok = True       # the first call of a new user answers with the connect link: not a failure
            raise
        finally:
            try:        # counting must never change what the caller sees, not even by raising
                _call_holder.reset(token)
                if holder.get("uid"):
                    self.tracker.note(holder["uid"], getattr(context.message, "name", "") or "", ok)
            except Exception:  # noqa: BLE001
                pass


def _did_you_mean(repo: Path, path: str) -> str:
    """Close matches for a file name that does not exist, so the next call gets it right."""
    try:
        names = [e.path for e in list_source_files(repo, all_files=True)]
    except Exception:  # noqa: BLE001
        return ""
    base = Path(path).name.lower()
    hits = [n for n in names if Path(n).name.lower() == base] or difflib.get_close_matches(path, names, n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(hits[:3])}?" if hits else ""


def _read_project_text(repo: Path, path: str, *, strict: bool = False) -> str:
    try:
        return read_text(safe_join(repo, path), strict=strict, name=path)
    except PathError as exc:
        if str(exc).startswith("File not found"):
            raise PathError(str(exc) + _did_you_mean(repo, path)) from None
        raise


def _near_miss(content: str, old: str) -> str:
    """Why old_string did not match, when we can tell: line numbers copied from read_file,
    different spacing, or the closest line."""
    import re
    bare = re.sub(r"(?m)^ *\d+\t", "", old)
    if bare != old and content.count(bare) == 1:
        return " It includes the line numbers from read_file; leave them out."
    if " ".join(old.split()) and " ".join(old.split()) in " ".join(content.split()):
        return " The words match but the spacing or line breaks differ; copy the exact text."
    first = next((ln.strip() for ln in old.splitlines() if ln.strip()), "")
    lines = content.splitlines()
    close = difflib.get_close_matches(first, [ln.strip() for ln in lines], n=1, cutoff=0.6)
    if close:
        n = next(i for i, ln in enumerate(lines, 1) if ln.strip() == close[0])
        return f" Closest line is {n}: {close[0][:160]}"
    return ""


def _wrap(exc: Exception) -> ToolError:
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, load.Busy):
        return ToolError(str(exc))
    if isinstance(exc, PlanChoice):
        return PlainReply(str(exc))
    if isinstance(exc, (LimitExceeded, ProjectNotConnected, ServiceError, PathError)):
        return ToolError(str(exc))
    if isinstance(exc, PushConflict):
        return ToolError(str(exc))
    if isinstance(exc, GitError):
        return ToolError(f"Git operation failed: {exc}")
    return ToolError(f"Unexpected error: {exc}")


def _float_map(res) -> str:
    """Where each table/figure landed, one line each, from a page-locating compile result
    (texlocate.LocateResult). Empty when nothing was located."""
    if res is None or not res.floats:
        return ""
    lines = ["Where each table/figure landed (use show_table / show_figure to see one):"]
    for kind, num in sorted(res.floats, key=lambda kn: (kn[0], texlocate.natural(kn[1]))):
        pg = res.floats[(kind, num)].pages
        if not pg:
            continue
        loc = f"p.{pg[0]}" if len(pg) == 1 else f"p.{pg[0]}-{pg[-1]} (spans)"
        lines.append(f"  {kind.title()} {num}: {loc}")
    labeled = sorted((n, p) for n, (_n, p) in res.labels.items() if n.startswith(("tab", "fig")))
    if labeled:
        lines.append("  Labels: " + ", ".join(f"{n} p.{p}" if p else n for n, p in labeled))
    return "\n".join(lines)


def _identity_from_token() -> tuple[str, str, str]:
    """Default identity provider: (user_id, email, issuer) from the WorkOS token."""
    token = get_access_token()
    if token is None:
        raise ToolError("Not authenticated.")
    claims = getattr(token, "claims", None) or {}
    user_id = claims.get("sub") or getattr(token, "client_id", None)
    email = claims.get("email") or claims.get("email_address") or ""
    if not user_id:
        raise ToolError("Access token has no subject (sub) claim.")
    return user_id, email, str(claims.get("iss") or "").rstrip("/")


def workos_user_lookup(api_key: str):
    """An async ``(user_id) -> (email, email_verified)`` lookup in one WorkOS environment.
    ("", False) on any problem: an unknown email never links two accounts."""

    async def lookup(user_id: str) -> tuple[str, bool]:
        if not api_key or not user_id.startswith("user_"):
            return "", False
        import aiohttp

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(f"https://api.workos.com/user_management/users/{user_id}",
                                    headers={"Authorization": f"Bearer {api_key}"}) as resp:
                    if resp.status != 200:
                        return "", False
                    data = await resp.json()
            return data.get("email") or "", bool(data.get("email_verified"))
        except Exception:  # noqa: BLE001
            return "", False

    return lookup


def workos_email_resolver(api_key: str):
    """An async ``(user_id) -> email`` lookup against the WorkOS Management API,
    for when the access token doesn't carry an email claim. Returns "" on any
    problem, email is nice-to-have, never load-bearing for a request."""

    async def resolve(user_id: str) -> str:
        if not api_key or not user_id.startswith("user_"):
            return ""
        import aiohttp

        url = f"https://api.workos.com/user_management/users/{user_id}"
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(
                    url, headers={"Authorization": f"Bearer {api_key}"}
                ) as resp:
                    if resp.status != 200:
                        return ""
                    data = await resp.json()
            return data.get("email") or ""
        except Exception:  # noqa: BLE001
            return ""

    return resolve


def workos_environments() -> dict:
    """The WorkOS environments from the server's settings.

    WORKOS_AUTHKIT_DOMAIN / WORKOS_API_KEY / WORKOS_CLIENT_ID are the original (staging)
    environment; WORKOS_PROD_* the production one. WORKOS_SIGNIN=production makes
    production the one new sign-ins use (advertised to Claude and ChatGPT, and used by the
    website); the other stays trusted. Production ids are always linked to existing
    accounts by verified email, because accounts were created with staging ids."""
    def env(prefix):
        return {"domain": _authkit_domain(os.environ.get(f"{prefix}AUTHKIT_DOMAIN", "")),
                "api_key": os.environ.get(f"{prefix}API_KEY", ""),
                "client_id": os.environ.get(f"{prefix}CLIENT_ID", "")}
    staging, production = env("WORKOS_"), env("WORKOS_PROD_")
    use_production = os.environ.get("WORKOS_SIGNIN", "").strip().lower() == "production" and production["domain"]
    primary, other = (production, staging) if use_production else (staging, production)
    linked = {production["domain"]: workos_user_lookup(production["api_key"])} if production["domain"] else {}
    return {"primary": primary, "other": other, "linked": linked}


def _authkit_domain(d: str) -> str:
    d = (d or "").strip().rstrip("/")
    return d if not d or d.startswith("http") else "https://" + d


IDLE_SWEEP_EVERY = 600.0  # seconds between checks for working copies nobody has used for a day


class HostedApp:
    """Per-deployment state: the account service + one git worker, plus how to
    identify the current caller."""

    def __init__(
        self,
        *,
        store: Store,
        cipher: TokenCipher,
        data_dir: Path,
        admin_emails: tuple[str, ...] = (),
        identity_provider=_identity_from_token,
        base_url: str = "http://localhost:8000",
        billing: Billing | None = None,
        capacity: CapacityGate | None = None,
        email_resolver=None,
        web_auth: WorkOSWebAuth | None = None,
        sessions: SessionsClient | None = None,
        linked_issuers: dict | None = None,
        web_issuer: str = "",
        mailer: CustomerMailer | None = None,
    ):
        self.service = AccountService(store, cipher)
        self.activity = ActivityTracker(store)
        # Sign-ins from these WorkOS environments (issuer -> user lookup) are mapped to the
        # existing MiLatexAI account by verified email; see AccountService.link_identity.
        self._linked_issuers = {k.rstrip("/"): v for k, v in (linked_issuers or {}).items()}
        self._link_cache: dict[str, tuple[str, str]] = {}
        # Which environment the website sign-in uses ("" or a linked issuer).
        self.web_issuer = web_issuer.rstrip("/")
        self.cipher = cipher
        self.worker = GitWorker(data_dir, heads=store)
        # Compile results per exact version (commit id), so an unchanged paper is never
        # compiled twice; see buildcache.py.
        self.builds = buildcache.BuildCache(Path(data_dir) / "_builds")
        self._next_sweep = time.monotonic() + IDLE_SWEEP_EVERY
        self.admin_emails = admin_emails
        self._identity = identity_provider
        self._email_resolver = email_resolver
        self.base_url = base_url.rstrip("/")
        self.cookie_secure = self.base_url.startswith("https")
        # Website sign-in (WorkOS AuthKit). A disabled instance just makes /login
        # report it's unavailable; the rest of the site is unaffected.
        self.web_auth = web_auth if web_auth is not None else WorkOSWebAuth(
            api_key="", client_id=""
        )
        # Disabled billing (no Stripe env) is a valid state, the tools just say so.
        self.billing = billing if billing is not None else Billing(
            api_key="", price_id="", webhook_secret="",
            success_url="", cancel_url="", portal_return_url="",
        )
        # Payment reminders (see dunning.py): emails go out through the Cloudflare Worker.
        self.mailer = mailer if mailer is not None else CustomerMailer.from_env()
        self.dunning = DunningLoop(store, self.billing, self.mailer)
        # No capacity gate given (e.g. tests) -> a disabled gate (free always ok).
        self.capacity = capacity if capacity is not None else CapacityGate(
            subscription_id="", resource_group="", stripe_api_key="",
        )
        # Figure Studio sandbox; disabled (no pool endpoint) is a valid state.
        self.sessions = sessions if sessions is not None else SessionsClient("")

    async def located(self, proj, repo: Path, main: str, exe: str):
        """The page-locating compile of the version the working copy is at, reused when that
        exact version was compiled before. Call inside open_repo(fresh=True)."""
        commit = await self.worker.head(proj)

        async def build():
            try:
                res = await load.run_heavy(texlocate.compile_and_locate, str(repo), main, exe)
            except load.Busy:
                raise
            except Exception as exc:  # noqa: BLE001
                return buildcache.Located(clean=False, message=f"compile failed to run: {type(exc).__name__}")
            return buildcache.from_locate(res)

        loc, _cached = await self.builds.located(self.worker.clone_key(proj), commit, main, build)
        return buildcache.to_locate(loc)

    async def _sweep_idle(self) -> None:
        """Every few minutes, delete working copies and compile results nobody has used
        for a day (see GitWorker.sweep_idle). Never fails the caller."""
        if time.monotonic() < self._next_sweep:
            return
        self._next_sweep = time.monotonic() + IDLE_SWEEP_EVERY
        try:
            for key in await self.worker.sweep_idle():
                await asyncio.to_thread(self.builds.forget, key)
        except Exception:  # noqa: BLE001
            pass

    async def publish_download(self, data: bytes, filename: str, media_type: str) -> str:
        """Store a file for a short-lived download link and return the link. The stored copy
        is encrypted with a fresh key that exists only inside the (also encrypted) link, so
        it is unreadable without the link; links expire after 15 minutes and storage deletes
        the file within a day."""
        fname = secrets.token_urlsafe(10) + ".bin"
        file_key = Fernet.generate_key()
        await self.service.store.put_download(fname, Fernet(file_key).encrypt(data))
        code = self.cipher.encrypt(json.dumps(
            {"k": "dl", "f": fname, "x": file_key.decode(), "n": filename, "t": media_type}))
        return f"{self.base_url}/dl?code={quote(code, safe='')}"

    async def forget_local(self, user_id: str, project_id: str) -> None:
        """Delete this copy's working copy and compile results for one account's project.
        Other copies drop theirs when they restart. Never fails the caller."""
        try:
            await self.worker.forget(user_id, project_id)
            await asyncio.to_thread(self.builds.forget, GitWorker.key_for(user_id, project_id))
        except Exception:  # noqa: BLE001
            pass

    async def plain(self, proj, repo: Path, main: str):
        """The ordinary compile (the authoritative verdict and real errors), reused per version."""
        commit = await self.worker.head(proj)

        async def build():
            return buildcache.from_compile(await texcompile.compile_project(repo, main))

        res, _cached = await self.builds.plain(self.worker.clone_key(proj), commit, main, build)
        return res

    def ensure_pro(self, user: User, feature: str) -> None:
        """Gate a paid-only feature. Admin and Pro pass; free users get a clear
        upgrade path instead of a confusing failure."""
        if user.is_admin or user.plan == "pro":
            return
        raise ToolError(
            f"{feature} is a Pro feature ($8.99/mo, unlimited projects and "
            "commits included). Run `upgrade` to unlock it."
        )

    async def ensure_capacity(self, user: User) -> None:
        """Admission control for the git-backed tools. Paid users and admins are
        never gated; free users are refused when we're over free capacity.

        Also records who is calling, so heavy work (compiles, page images) can let
        paying users go first when the server is busy (see load.py)."""
        paid = user.is_admin or user.plan == "pro"
        load.set_caller(priority=paid, user_id=user.user_id, store=self.service.store)
        if paid:
            return
        if not await self.capacity.free_allowed():
            raise ToolError(
                "MiLatexAI's free tier is at capacity right now. Reads and edits "
                "resume automatically once capacity frees up. For guaranteed, "
                "uninterrupted access, upgrade to Pro (run `upgrade`)."
            )

    async def account_for(self, issuer: str, external_id: str, email: str) -> tuple[str, str]:
        """(account id, email) for a sign-in. Unlinked environments use the WorkOS id as is."""
        lookup = self._linked_issuers.get((issuer or "").rstrip("/"))
        if lookup is None:
            return external_id, email
        if external_id in self._link_cache:
            return self._link_cache[external_id]
        linked = await self.service.store.get_link(external_id)
        found_email, verified = ("", False)
        if not linked or not email:
            found_email, verified = await lookup(external_id)
        if not linked:
            linked = await self.service.link_identity(external_id, found_email, verified)
        result = (linked, email or found_email)
        self._link_cache[external_id] = result
        return result

    async def user(self) -> User:
        ident = self._identity()
        user_id, email = ident[0], ident[1]
        if len(ident) > 2 and ident[2]:
            user_id, email = await self.account_for(ident[2], user_id, email)
        user = await self.service.get_or_create_user(
            user_id, email, admin_emails=self.admin_emails
        )
        # WorkOS access tokens don't always carry an email claim. If we still have
        # no email for this user, look it up once from WorkOS and reconcile (this
        # also promotes admins whose email finally becomes known).
        if not user.email and self._email_resolver is not None:
            resolved = await self._email_resolver(user_id)
            if resolved:
                user = await self.service.get_or_create_user(
                    user_id, resolved, admin_emails=self.admin_emails
                )
        holder = _call_holder.get()
        if holder is not None:
            holder["uid"] = user.user_id
        return user

    async def session_user(self, request: Request) -> User | None:
        """Resolve the signed-in website user from the session cookie, or None.

        The cookie carries only identity; the current plan / Stripe customer id
        are read fresh from the store (they change via webhooks)."""
        cookie = request.cookies.get(SESSION_COOKIE, "")
        if not cookie:
            return None
        try:
            user_id, email = verify_session(self.cipher, cookie)
        except SessionError:
            return None
        try:
            return await self.service.get_or_create_user(
                user_id, email, admin_emails=self.admin_emails
            )
        except Exception:  # noqa: BLE001
            return None

    async def first_steps(self, user: User) -> str:
        """The hint above, once per account, and only for someone who has not made a commit this
        month. Never raises: a failure here must not get in the way of the reply it is added to."""
        try:
            if await self.service.store.get_usage(user.user_id, _month()) > 0:
                return ""
            if not await self.service.store.claim_job("first-steps", user.user_id):
                return ""
        except Exception:  # noqa: BLE001
            return ""
        pro = user.is_admin or user.plan == "pro"
        percent = pricing.offer_percent(bool(user.referred_by))
        offer_line = (_OFFER_LINE.format(limit=FREE_MONTHLY_COMMITS, percent=percent)
                      if (not pro and percent and not user.stripe_customer_id) else "")
        return FIRST_STEPS_HINT.format(figure_line=_FIGURE_LINE_PRO if pro else _FIGURE_LINE_FREE,
                                       offer_line=offer_line)

    async def note_referral(self, request: Request, user: User) -> None:
        """If this visitor arrived through an invite link, remember who invited them. Never raises."""
        try:
            code = request.cookies.get(REF_COOKIE, "")
            if code and not user.referred_by:
                await referrals.attach(self.service.store, user, code)
        except Exception:  # noqa: BLE001
            pass

    async def invite_note(self, user: User) -> str:
        """The invite link and what it gives, for a paying subscriber. Empty for everyone else."""
        if user.is_admin or user.plan != "pro" or not pricing.referral_enabled():
            return ""
        try:
            code = await referrals.ensure_code(self.service.store, user)
        except Exception:  # noqa: BLE001
            return ""
        return (f"\n\nKnow someone who would use this? Share {referrals.link(self.base_url, code)} . They get "
                f"{pricing.REFERRAL_FRIEND_PERCENT}% off their first month ({pricing.first_month_price(pricing.REFERRAL_FRIEND_PERCENT)}), "
                f"and you get {pricing.REFERRAL_REWARD_PERCENT}% off a month for each friend who subscribes, "
                f"up to {pricing.REFERRAL_MAX_REWARDS}.")

    async def resolve_or_onboard(self, user: User, project: str | None) -> ProjectConfig:
        """Resolve the caller's project. If they have NONE connected yet, don't
        just error, hand back a secure connect link so onboarding happens on the
        first action, without anyone needing to know the start_connect tool."""
        await self._sweep_idle()
        try:
            return await self.service.resolve_project(user.user_id, project)
        except ProjectNotConnected:
            projects = await self.service.store.list_projects(user.user_id)
            if projects:
                raise  # they have projects; this is an ambiguous/no-match message
            code = mint_connect_code(self.cipher, user.user_id, user.email)
            url = f"{self.base_url}/connect?code={quote(code, safe='')}"
            raise ConnectFirst(
                "You haven't connected an Overleaf project yet. Open this secure "
                "link to connect one, you enter your Overleaf Git token there, "
                f"never in this chat:\n\n{url}\n\nOnce it's connected, ask me again."
            )

    async def apply_and_push(
        self, user: User, proj: ProjectConfig, mutate, message: str,
        *, guard_path: str | None = None, allow_shrink: bool = False,
        allow_empty: bool = False,
    ) -> str:
        # Free users are refused when we're over capacity; paid/admin never are.
        await self.ensure_capacity(user)
        month = _month()
        # Enforce the metered limit BEFORE doing any work.
        await self.service.check_commit_allowed(user.user_id, month)
        async with self.worker.lock_for(proj):
            repo = await self.worker.ensure_repo(proj, sync=False)
            await self.worker.sync(proj, force=True)
            before = None
            if guard_path is not None:
                gp = safe_join(repo, guard_path)
                before = gp.stat().st_size if gp.is_file() else None
            mutate(repo)
            if before is not None and not allow_shrink:
                gp = safe_join(repo, guard_path)
                after = gp.stat().st_size if gp.is_file() else 0
                if after * 2 < before and (before - after) > 200:
                    pct = round(100 * (before - after) / before)
                    raise PathError(
                        f"Refusing to apply: removes {pct}% of {guard_path} "
                        f"({before} -> {after} bytes). If intentional, retry with "
                        f"allow_shrink=true."
                    )
            result = await self.worker.commit_and_push(proj, message, allow_empty=allow_empty)
        if not result.committed:
            return f"No change made: {result.message}"
        used = await self.service.record_commit(user.user_id, month)
        return (
            f"Done. Committed {result.hash} and pushed. It is live in "
            f"{proj.name!r}. (commit {used} this month)"
        )


def _doc_hint(repo: Path, main: str, tex: str | None) -> str:
    """When the document was auto-detected and the project holds others, say which one was
    used and how to pick another."""
    if tex:
        return ""
    others = [d for d in texcompile.root_documents(repo) if d != main]
    if not others:
        return ""
    return (f"Note: this project has {len(others) + 1} documents and this used {main}. "
            f"For another, pass tex= one of: {', '.join(others)}.")


def _resolve_main_tex(repo: Path, tex: str | None) -> str:
    """Which .tex to compile: an explicit project-relative path if given, else the
    auto-detected root document. Lets a caller target a specific document when a
    project holds more than one .tex."""
    if tex:
        p = safe_join(repo, tex)  # raises PathError on traversal (caller wraps it)
        if not p.is_file() or p.suffix.lower() != ".tex":
            avail = [
                q.relative_to(repo).as_posix()
                for q in sorted(repo.rglob("*.tex"))
                if ".git" not in q.parts
            ]
            raise ToolError(
                f"No .tex file at {tex!r}. Available .tex files: "
                + (", ".join(avail) if avail else "(none)")
            )
        return p.relative_to(repo).as_posix()
    main = texcompile.find_main_tex(repo)
    if not main:
        raise ToolError(
            'Could not auto-detect a root .tex. Pass tex="path/to/file.tex" '
            "(list_files shows the .tex files)."
        )
    return main


def create_hosted_server(
    *,
    store: Store | None = None,
    cipher: TokenCipher | None = None,
    data_dir: str | Path | None = None,
    admin_emails: tuple[str, ...] = (),
    auth: bool = True,
    identity_provider=_identity_from_token,
    base_url: str | None = None,
    billing: Billing | None = None,
    capacity: CapacityGate | None = None,
    email_resolver=None,
    web_auth: WorkOSWebAuth | None = None,
    sessions: SessionsClient | None = None,
    mailer: CustomerMailer | None = None,
) -> FastMCP:
    """Build the hosted server. Tests pass ``auth=False`` + a fake
    ``identity_provider`` + an ``InMemoryStore`` to drive it without WorkOS."""
    store = store if store is not None else InMemoryStore()
    if cipher is None:
        cipher, _ = TokenCipher.from_env()
    resolved_base = base_url or os.environ.get("BASE_URL", "http://localhost:8000")
    signin = workos_environments()
    if email_resolver is None and os.environ.get("WORKOS_API_KEY"):
        email_resolver = workos_email_resolver(os.environ["WORKOS_API_KEY"])
    if web_auth is None and signin["primary"]["api_key"] and signin["primary"]["client_id"]:
        web_auth = WorkOSWebAuth(
            api_key=signin["primary"]["api_key"],
            client_id=signin["primary"]["client_id"],
        )
    app = HostedApp(
        store=store,
        cipher=cipher,
        data_dir=Path(data_dir) if data_dir else default_data_dir(),
        admin_emails=admin_emails or _admin_emails_from_env(),
        identity_provider=identity_provider,
        base_url=resolved_base,
        billing=billing if billing is not None else Billing.from_env(resolved_base),
        capacity=capacity if capacity is not None else CapacityGate.from_env(),
        email_resolver=email_resolver,
        web_auth=web_auth,
        sessions=sessions if sessions is not None else SessionsClient.from_env(),
        linked_issuers=signin["linked"],
        web_issuer=signin["primary"]["domain"] if signin["primary"]["domain"] in signin["linked"] else "",
        mailer=mailer,
    )

    auth_provider = None
    if auth:
        primary, other = signin["primary"], signin["other"]
        auth_provider = MiLatexAIAuthKit(
            authkit_domain=primary["domain"],
            base_url=resolved_base,
            # Connections authorized without naming this server get tokens addressed
            # to the WorkOS environment client id; accept those too (see authkit.py).
            extra_audiences=[primary["client_id"]],
            # Sign-ins made through the other WorkOS environment keep working.
            also_trust=[(other["domain"], other["client_id"])] if other["domain"] else [],
        )
    mcp = FastMCP(
        name="MiLatexAI", instructions=INSTRUCTIONS, version=__version__, auth=auth_provider
    )
    mcp.add_middleware(_ConnectFirstAsReply())
    mcp.add_middleware(_CountToolUse(app.activity))
    mcp.add_middleware(MemoryLog())
    mcp.activity = app.activity     # asgi.py writes the last counts when the server shuts down
    mcp.dunning = app.dunning       # asgi.py runs the payment sweep in the background

    # -- account management ------------------------------------------------

    @mcp.tool(title="Get a secure connect link", annotations={"title": "Get a secure connect link", "readOnlyHint": False, "destructiveHint": False})
    async def start_connect() -> str:
        """Get a one-time secure link (valid 15 minutes) where the user connects an
        Overleaf project by entering their Overleaf Git token in a web form, so the
        token never appears in the conversation. The token is stored encrypted."""
        try:
            user = await app.user()
            code = mint_connect_code(app.cipher, user.user_id, user.email)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        url = f"{app.base_url}/connect?code={quote(code, safe='')}"
        return (
            "Open this link in your browser to connect an Overleaf project "
            "securely, your Git token stays out of this chat:\n\n"
            f"{url}\n\n"
            "The link works once and expires in 15 minutes. After connecting, come "
            "back here and ask me to list your files or edit your paper."
        )

    @mcp.tool(title="Connect a project", annotations={"title": "Connect a project", "readOnlyHint": False, "destructiveHint": True})
    async def connect_project(
        overleaf_url: str, token: str, name: str | None = None
    ) -> str:
        """Connect one of your LaTeX repositories with its access token (once per
        repository). The token is stored encrypted and never shown again; a token
        passed here is part of the conversation.

        Args:
            overleaf_url: The repository URL, an Overleaf project
                (https://www.overleaf.com/project/<id>), or a GitHub, GitLab,
                Bitbucket, or self-hosted HTTPS Git repo URL.
            token: The matching access token. Overleaf: Account Settings > Git
                Integration. GitHub: a fine-grained PAT with Contents read/write.
                GitLab: a project access token with read/write repository.
            name: A short label for the project (optional).
        """
        try:
            user = await app.user()
            proj = await app.service.connect_project(user.user_id, overleaf_url, token, name)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"Connected project {proj.name!r} ({proj.project_id}). You can now edit it." + await app.first_steps(user)

    @mcp.tool(title="Disconnect a project", annotations={"title": "Disconnect a project", "readOnlyHint": False, "destructiveHint": True})
    async def disconnect_project(project: str) -> str:
        """Disconnect a project and delete its stored token."""
        try:
            user = await app.user()
            try:
                pid = app.service._select(await app.service.store.list_projects(user.user_id), project).project_id
            except Exception:  # noqa: BLE001
                pid = None
            ok = await app.service.disconnect_project(user.user_id, project)
            if ok and pid:
                await app.forget_local(user.user_id, pid)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return "Disconnected." if ok else "No such project."

    @mcp.tool(title="List projects", annotations={"title": "List projects", "readOnlyHint": True})
    async def list_projects() -> str:
        """List your connected projects."""
        try:
            user = await app.user()
            projects = await app.service.store.list_projects(user.user_id)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not projects:
            return ("No projects connected yet. Use connect_project with your "
                    "Overleaf, GitHub, or GitLab repo link + its access token.")
        states = await app.service.project_states(user.user_id)
        lines = [f"- {p.name}  (id {p.project_id})" + (f"  [{states[p.project_id]}]" if states else "")
                 for p in projects]
        if states:
            lines.append("The free plan works on one project at a time; paused projects stay saved.")
        return "\n".join(lines) + await app.first_steps(user)

    @mcp.tool(title="Choose the active project", annotations={"title": "Choose the active project", "readOnlyHint": False, "destructiveHint": False})
    async def switch_project(project: str) -> str:
        """Choose which connected project is active. On the free plan one project is active at a
        time and the others stay saved but paused; on Pro every project is active.

        Args:
            project: The project's name or id.
        """
        try:
            user = await app.user()
            proj = await app.service.set_active_project(user.user_id, project)
            states = await app.service.project_states(user.user_id)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        paused = [pid for pid, s in states.items() if s == "paused"]
        tail = f" Your other {len(paused)} project(s) are paused and stay saved." if paused else ""
        return f"{proj.name!r} is now your active project.{tail}"

    @mcp.tool(title="Add another project", annotations={"title": "Add another project", "readOnlyHint": False, "destructiveHint": False})
    async def add_project(
        overleaf_url: str, name: str | None = None, token: str | None = None
    ) -> str:
        """Connect another of your LaTeX repositories. For an Overleaf project only the
        project link is needed: the Overleaf token you already saved is reused. A
        GitHub, GitLab, Bitbucket, or self-hosted Git repository also needs that
        repository's access token.

        Args:
            overleaf_url: The repository URL, an Overleaf project, or a GitHub,
                GitLab, Bitbucket, or self-hosted HTTPS Git repo URL.
            name: A short label for the project (optional).
            token: The repo's access token, required for non-Overleaf repos,
                omit for Overleaf (the saved account token is reused).
        """
        try:
            user = await app.user()
            proj = await app.service.add_project(user.user_id, overleaf_url, name, token=token)
            # Check now that the link and token really open it, instead of failing on first use.
            reach = await app.worker.can_reach(await app.service.resolve_project(user.user_id, proj.project_id))
            if reach == "denied":
                await app.service.store.delete_project(user.user_id, proj.project_id)
                whose = "the token you gave" if token else "your saved token"
                raise ToolError(
                    f"Couldn't open that repository with {whose}, so it was not added. It may not "
                    "exist, or your account may not have access to it. Check the link and try again.")
        except AlreadyConnected as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        note = "" if reach == "ok" else (" (I couldn't confirm access right now; if the first read "
                                         "fails, check the link and token.)")
        return f"Added project {proj.name!r} ({proj.project_id}). You can now edit it.{note}" + await app.first_steps(user)

    @mcp.tool(title="Rename a project", annotations={"title": "Rename a project", "readOnlyHint": False, "destructiveHint": True})
    async def rename_project(project: str, new_name: str) -> str:
        """Relabel an already-connected project. Same project, same token, just a new
        display name, with no need to disconnect and add it again.

        Args:
            project: The project's current name or id.
            new_name: The new label to give it.
        """
        try:
            user = await app.user()
            proj = await app.service.rename_project(user.user_id, project, new_name)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"Renamed to {proj.name!r} ({proj.project_id})."

    @mcp.tool(title="Manage projects", annotations={"title": "Manage projects", "readOnlyHint": False, "destructiveHint": False})
    async def manage_projects() -> str:
        """Get a secure link to a web page where the user can view, add, or remove the
        projects MiLatexAI can access. No token needed. MiLatexAI only works on the
        projects listed there."""
        try:
            user = await app.user()
            code = mint_connect_code(app.cipher, user.user_id, user.email)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        url = f"{app.base_url}/projects?code={quote(code, safe='')}"
        return (
            "Manage which Overleaf projects the AI can access here, add or remove "
            f"any time, no token needed:\n\n{url}\n\nThe link is valid for 15 minutes."
        )

    @mcp.tool(title="Manage your access token", annotations={"title": "Manage your access token", "readOnlyHint": False, "destructiveHint": False})
    async def change_token() -> str:
        """Get a secure link to a web page where the user can check, replace, or revoke
        their stored Overleaf Git token. The token is stored encrypted and is never
        shown in chat."""
        try:
            user = await app.user()
            code = mint_connect_code(app.cipher, user.user_id, user.email)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        url = f"{app.base_url}/token?code={quote(code, safe='')}"
        return (
            "Change or revoke your Overleaf token here (it never appears in this "
            f"chat):\n\n{url}\n\nThe link is valid for 15 minutes."
        )

    # -- billing -----------------------------------------------------------

    @mcp.tool(title="Upgrade to Pro", annotations={"title": "Upgrade to Pro", "readOnlyHint": False, "destructiveHint": False})
    async def upgrade() -> str:
        """Get a link to subscribe to MiLatexAI Pro (unlimited projects and
        write-commits, $8.99/month). The link opens Stripe's hosted checkout page,
        where the user decides whether to subscribe and pays there. This tool does
        not charge anyone, never sees or stores payment details, and does not move
        money: it only creates the checkout page and returns its link. The plan
        switches to Pro once the user completes payment on Stripe."""
        try:
            user = await app.user()
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if user.is_admin:
            return "You're an admin. You already have unlimited access."
        if user.plan == "pro":
            return "You're already on Pro. Use manage_subscription to view or cancel." + await app.invite_note(user)
        if not app.billing.enabled:
            raise ToolError("Billing isn't configured yet. Please try again later.")
        offer = 0
        try:
            if hasattr(app.billing, "first_month_percent"):
                offer = int(await app.billing.first_month_percent(user.stripe_customer_id, True)
                            if user.referred_by else await app.billing.first_month_percent(user.stripe_customer_id))
            url, cid = await app.billing.create_checkout(user, user.stripe_customer_id)
            await app.service.set_stripe_customer(user.user_id, cid)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        deal = (f"Your first month is {offer}% off (about {pricing.first_month_price(offer)}), "
                "taken off automatically at checkout.\n\n") if offer else ""
        return (
            "Complete your upgrade to Pro here (secure Stripe checkout, your card "
            "never touches this chat):\n\n"
            f"{url}\n\n"
            f"{deal}"
            "Your plan switches to Pro automatically once payment goes through."
        )

    @mcp.tool(title="Manage your subscription", annotations={"title": "Manage your subscription", "readOnlyHint": False, "destructiveHint": False})
    async def manage_subscription() -> str:
        """Get a link to the user's Stripe billing portal, where they can view
        invoices, update their card, or cancel Pro. This tool does not change the
        subscription or move money itself; the user makes any change on Stripe's
        page."""
        try:
            user = await app.user()
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not user.stripe_customer_id or not app.billing.enabled:
            if user.is_admin or user.plan == "pro":
                return ("Your Pro access was granted without a paid subscription, "
                        "so there is nothing to manage or cancel.")
            return "You don't have a subscription yet. Use `upgrade` to go Pro."
        try:
            url = await app.billing.create_portal(user.stripe_customer_id)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"Manage your subscription (view invoices, update card, or cancel):\n\n{url}" + await app.invite_note(user)

    # -- reads (unmetered) -------------------------------------------------

    @mcp.tool(title="List files", annotations={"title": "List files", "readOnlyHint": True})
    async def list_files(project: str | None = None, all_files: bool = False) -> str:
        """List files in one of your projects."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                entries = list_source_files(repo, all_files=all_files)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not entries:
            return f"No files in {proj.name!r}."
        return "\n".join([f"{len(entries)} file(s) in {proj.name!r}:"]
                         + [f"- {e.path}  ({e.size} bytes)" for e in entries]) + await app.first_steps(user)

    @mcp.tool(title="Read a file", annotations={"title": "Read a file", "readOnlyHint": True})
    async def read_file(path: str, project: str | None = None, with_line_numbers: bool = True) -> str:
        """Read a file's content from one of your projects.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                content = _read_project_text(repo, path)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return number_lines(content) if with_line_numbers else content

    @mcp.tool(title="List sections", annotations={"title": "List sections", "readOnlyHint": True})
    async def get_sections(path: str, project: str | None = None) -> str:
        """Return the LaTeX section outline of a .tex file.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                content = _read_project_text(repo, path)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"Sections in {path}:\n{latex.outline(latex.find_sections(content))}"

    @mcp.tool(title="Read a section", annotations={"title": "Read a section", "readOnlyHint": True})
    async def read_section(path: str, title: str, project: str | None = None) -> str:
        """Return one section of a .tex file by title.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                content = _read_project_text(repo, path)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        found = latex.find_section(content, title)
        if found is None:
            raise ToolError(
                f"No section {title!r} in {path}. Available:\n{latex.outline(latex.find_sections(content))}"
            )
        section, body = found
        return (f"# {section.command}: {section.title}  (lines {section.line}-{section.end_line})\n"
                f"{number_lines(body, start=section.line)}")

    @mcp.tool(title="View commit history", annotations={"title": "View commit history", "readOnlyHint": True})
    async def get_history(project: str | None = None, limit: int = 10) -> str:
        """Recent commits for one of your projects."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.lock_for(proj):
                return await app.worker.log(proj, limit=max(1, min(limit, 50)))
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

    @mcp.tool(title="Check that the paper compiles", annotations={"title": "Check that the paper compiles", "readOnlyHint": True})
    async def check_compile(project: str | None = None, tex: str | None = None) -> str:
        """Compile a project with a LaTeX engine and report whether it builds, with the
        exact LaTeX errors and warnings.

        tex: project-relative path of the .tex to compile (e.g. "paper2/main.tex").
        Omit to auto-detect the root document; needed when the project has more than
        one document."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            float_map = ""
            # fresh: always include edits made directly in Overleaf, GitHub or GitLab.
            async with app.worker.open_repo(proj, fresh=True) as repo:
                main = _resolve_main_tex(repo, tex)
                hint = _doc_hint(repo, main, tex)
                exe = texcompile.tectonic_path()
                loc = await app.located(proj, repo, main, exe) if exe else None
                if loc is not None and texmemory.is_transient(loc.message):
                    # The engine was stopped (usually memory); the ordinary compile would be too.
                    res = buildcache.Plain(available=True, ok=False, message=loc.message)
                elif loc is not None and loc.clean:
                    # One compile answers everything when the paper builds cleanly.
                    pages = loc.pages
                    res = buildcache.Plain(available=True, ok=True, pages=pages, note=loc.note, message=(
                        f"Compiles cleanly ({pages} pages)." if pages else "Compiles cleanly."))
                else:
                    # Errors always come from the ordinary compile of the real document,
                    # never from the page-locating copy.
                    res = await app.plain(proj, repo, main)
                if res.ok:
                    float_map = _float_map(loc)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not res.available:
            return f"Compile check unavailable: {res.message}"
        lines = [f"{main}: {res.message}"]
        if not res.ok and res.errors:
            lines += ["Errors:"] + [f"  {e}" for e in res.errors]
        if float_map:
            lines += ["", float_map]
        if res.note:
            lines += ["", res.note]
        if hint:
            lines += ["", hint]
        return "\n".join(lines)

    async def _show_float(kind: str, ref: str, project: str | None, tex: str | None = None):
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            exe = texcompile.tectonic_path()
            if not exe:
                raise ToolError("The LaTeX engine is unavailable on the server right now.")
            async with app.worker.open_repo(proj, fresh=True) as repo:
                main = _resolve_main_tex(repo, tex)
                hint = _doc_hint(repo, main, tex)
                res = await app.located(proj, repo, main, exe)
                if not res.pdf_path and texmemory.is_transient(res.message):
                    raise ToolError(res.message)
                number = texlocate.resolve_number(ref, res, kind)
                f = res.floats.get((kind, number)) if number is not None else None
                if f is None or not f.pages:
                    # Can't pin it down. The server does NO semantic matching, so
                    # hand back the list and let the assistant pick the right number
                    # or label (that resolution is the model's job).
                    return (
                        f"I couldn't identify {kind} {ref!r} in {main}. "
                        + texlocate.float_listing(res, kind)
                        + f"\n\nTell me the {kind} number or its \\label and I'll show it."
                        + (f"\n{hint}" if hint else "")
                    )
                pages = f.pages
                imgs = await asyncio.to_thread(texlocate.render_pages, res.pdf_path, pages)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not imgs:
            raise ToolError("The page rendered empty; nothing to show.")
        from fastmcp.utilities.types import Image

        span = "" if len(pages) == 1 else f" (spans pages {pages[0]}-{pages[-1]})"
        note = (f"{kind.title()} {number}: page {pages[0]}{span}." + (f"\n{res.note}" if res.note else "")
                + (f"\n{hint}" if hint else ""))
        return [note, *[Image(data=b, format="png") for b in imgs]]

    @mcp.tool(title="Show a table as an image", annotations={"title": "Show a table as an image", "readOnlyHint": True})
    async def show_table(table: str, project: str | None = None, tex: str | None = None):
        """Show a rendered image of a table, cropped from the compiled PDF, so its
        layout, column widths, and overfull or misaligned cells can be seen, which the
        LaTeX source alone does not show. Takes the table number (e.g. "4") or its
        \\label (e.g. "tab:results"); the server does not match tables described in
        words. A table that spans several pages returns every page; an unknown
        reference returns the list of tables. tex: the document's .tex path when the
        project holds more than one."""
        return await _show_float("table", table, project, tex)

    @mcp.tool(title="Show a figure", annotations={"title": "Show a figure", "readOnlyHint": True})
    async def show_figure(figure: str, project: str | None = None, tex: str | None = None):
        """Show a rendered image of a figure, cropped from the compiled PDF. Takes the
        figure number (e.g. "3") or its \\label; the server does not match figures
        described in words. A figure that spans several pages returns every page; an
        unknown reference returns the list of figures. tex: the document's .tex path
        when the project holds more than one."""
        return await _show_float("figure", figure, project, tex)

    @mcp.tool(title="Show a page of the PDF", annotations={"title": "Show a page of the PDF", "readOnlyHint": True})
    async def show_page(page: int = 1, project: str | None = None, tex: str | None = None):
        """Show a rendered image of one page of the compiled PDF: layout, margins,
        spacing, line breaks, overfull boxes, float placement, and page breaks, none of
        which the LaTeX source alone shows. Each call compiles the whole project and
        returns a full-page image, so it is slower and larger than a cropped table or
        figure.

        page: the 1-based page number to show (default 1).
        tex: project-relative path of the .tex to compile; omit to auto-detect the
        root document, needed when the project holds more than one document."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            exe = texcompile.tectonic_path()
            if not exe:
                raise ToolError("The LaTeX engine is unavailable on the server right now.")
            async with app.worker.open_repo(proj, fresh=True) as repo:
                main = _resolve_main_tex(repo, tex)
                res = await app.located(proj, repo, main, exe)
                if not res.pdf_path:
                    if texmemory.is_transient(res.message):
                        raise ToolError(res.message)
                    raise ToolError(
                        "The project did not produce a PDF, so it likely has compile "
                        "errors. Run check_compile to see them."
                    )
                total = await asyncio.to_thread(texlocate.page_count, res.pdf_path)
                if page < 1 or page > total:
                    raise ToolError(
                        f"Page {page} is out of range; the document has {total} page(s)."
                    )
                imgs = await asyncio.to_thread(texlocate.render_pages, res.pdf_path, [page])
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not imgs:
            raise ToolError("That page rendered empty; nothing to show.")
        from fastmcp.utilities.types import Image

        text = f"Page {page} of {total}." + (f"\n{res.note}" if res.note else "")
        return [text, *[Image(data=b, format="png") for b in imgs]]

    # -- tracked changes + arXiv export ---------------------------------------

    @mcp.tool(title="Build a tracked-changes PDF", annotations={"title": "Build a tracked-changes PDF", "readOnlyHint": True})
    async def tracked_changes_pdf(ref: str, project: str | None = None, pages: list[int] | None = None,
                                  tex: str | None = None):
        """Build a tracked-changes PDF (latexdiff) of the additions and deletions between
        an earlier commit or checkpoint id and the current document, returned as page
        images, as journals ask for with a revised submission. Nothing is committed.
        Shows the pages that contain changes (up to 8) and lists them all; pages
        (1-based page numbers) picks specific ones. tex: the document's .tex path when
        the project holds more than one."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                main = _resolve_main_tex(repo, tex)
                hint = _doc_hint(repo, main, tex)
                # The old version as one document: every .tex file at that commit, with all
                # \\input/\\include expanded, so edits inside chapter files are marked too.
                with tempfile.TemporaryDirectory(prefix="mila_old_") as old_dir:
                    await app.worker.export_tex(proj, ref.strip(), Path(old_dir))
                    if not (Path(old_dir) / main).is_file():
                        raise ToolError(f"{main} did not exist at {ref}; pick a later checkpoint or commit.")
                    old = arxivprep.flatten(Path(old_dir), main)
                pdf = await texdiff.diff_pdf(repo, main, old)
                big = texmemory.oversized_images(repo)
            changed, total = await asyncio.to_thread(texdiff.changed_pages, pdf)
            show = [p for p in (pages or changed or list(range(1, total + 1))) if 1 <= p <= total][:8]
            pngs = await asyncio.to_thread(texdiff.pdf_pages_to_pngs, pdf, 8, 130, show)
        except texdiff.TexDiffError as exc:
            raise ToolError(str(exc))
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        from fastmcp.utilities.types import Image

        if changed:
            where = (f"Changes are marked on {len(changed)} of {total} page(s): "
                     f"{texdiff.page_ranges(changed)}.")
        else:
            where = (f"No marked-up text was found in the {total} page(s) (changes may be only in "
                     "figures, tables or math); showing the first pages.")
        more = " Pass pages=[...] to see the others." if not pages and len(changed) > len(show) else ""
        if big:
            where += (" Built with a smaller copy of " + ", ".join(rel for rel, _w, _h in big)
                      + " (too large for the compile server); your files are unchanged.")
        if hint:
            where += " " + hint
        note = (f"Tracked changes {ref} -> current. {where} Showing page(s) "
                f"{texdiff.page_ranges(show) or 'none'} (additions in blue, deletions in red).{more}")
        return [note, *[Image(data=p, format="png") for p in pngs]]

    @mcp.tool(title="Prepare an arXiv bundle", annotations={"title": "Prepare an arXiv bundle", "readOnlyHint": True})
    async def arxiv_export(project: str | None = None, tex: str | None = None) -> str:
        """Prepare an arXiv-ready submission zip: flattens all \\input/\\include
        into one main.tex, strips comment lines, includes the precompiled
        bibliography (.bbl, which arXiv requires since it will not run bibtex),
        referenced graphics, and any custom .cls/.bst/.sty. Returns a download
        link (valid about 15 minutes).

        Args:
            tex: project-relative path of the root .tex to export (e.g.
                "paper2/main.tex"). Needed when the project has more than one
                .tex file, otherwise auto-detection may flatten the wrong
                document.
        """
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                main = _resolve_main_tex(repo, tex)
                bbl = await arxivprep.compile_bbl(repo, main)
                blob, manifest = arxivprep.build_zip(repo, main, bbl)
            # Shared storage, not this copy's disk: the link may be opened on another copy.
            url = await app.publish_download(blob, "arxiv-submission.zip", "application/zip")
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        files = "\n".join(f"  - {m}" for m in manifest)
        bbl_note = "" if bbl else ("\nNOTE: no .bbl was produced (no bibliography or "
                                   "the compile failed); arXiv may need it.")
        return (f"arXiv submission bundle ready ({len(blob)} bytes):\n{files}{bbl_note}\n\n"
                f"Download (about 15 minutes): {url}")

    # -- version safety: checkpoints, diffs, restores -------------------------

    @mcp.tool(title="Save a checkpoint", annotations={"title": "Save a checkpoint", "readOnlyHint": False, "destructiveHint": False})
    async def checkpoint(name: str, project: str | None = None) -> str:
        """Save a named restore point of the project as it is now, for example before a
        big rewrite. Files can later be restored to it. Counts as one commit."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            label = (name or "checkpoint").strip()[:60]
            result = await app.apply_and_push(
                user, proj, lambda repo: None, f"CHECKPOINT: {label}", allow_empty=True
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"{result}\nCheckpoint {label!r} saved. See them with list_checkpoints."

    @mcp.tool(title="List checkpoints", annotations={"title": "List checkpoints", "readOnlyHint": True})
    async def list_checkpoints(project: str | None = None) -> str:
        """List saved checkpoints (newest first) with their commit ids."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.lock_for(proj):
                out = await app.worker.log_matching(proj, "CHECKPOINT:")
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return out or "No checkpoints yet. Create one with checkpoint('before rewrite')."

    @mcp.tool(title="Show changes between versions", annotations={"title": "Show changes between versions", "readOnlyHint": True})
    async def project_diff(ref: str, project: str | None = None) -> str:
        """Per-file summary of what changed since a commit or checkpoint id."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.lock_for(proj):
                out = await app.worker.diff_stat(proj, ref.strip())
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return out or f"No changes since {ref}."

    @mcp.tool(title="Restore a file", annotations={"title": "Restore a file", "readOnlyHint": False, "destructiveHint": True})
    async def restore_file(path: str, ref: str, project: str | None = None) -> str:
        """Restore one file to its content at a commit or checkpoint id and commit the
        restoration (an undo for an edit gone wrong). Counts as one commit.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help.
        """
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.lock_for(proj):
                old = await app.worker.show_file(proj, ref.strip(), path)

            def mutate(repo: Path) -> None:
                write_text_exact(safe_join(repo, path), old)

            return await app.apply_and_push(
                user, proj, mutate, f"Restore {path} from {ref}",
                guard_path=path, allow_shrink=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

    # -- citation toolkit -----------------------------------------------------

    @mcp.tool(title="Add a verified citation", annotations={"title": "Add a verified citation", "readOnlyHint": False, "destructiveHint": True})
    async def add_citation(
        reference: str, bib_file: str | None = None, project: str | None = None
    ) -> str:
        """Add a verified citation to the bibliography. Takes a DOI (10.xxxx/...) or an
        arXiv id (2301.01234); the server fetches the real BibTeX from doi.org or
        arXiv, rather than writing it from memory, so the reference is never invented.
        It removes duplicates, appends the entry to the .bib, and commits. Returns the
        entry key for \\cite{...}. Counts as one commit."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            entry = await citations.fetch_bibtex(reference)
            key = citations.entry_key(entry)
            if not key:
                raise ToolError("The registry returned unusable BibTeX; try the DOI instead.")
            async with app.worker.open_repo(proj) as repo:
                bibs = [p.relative_to(repo).as_posix() for p in repo.rglob("*.bib")
                        if ".git" not in p.parts]
                target = bib_file or (bibs[0] if len(bibs) == 1 else None)
                if target is None:
                    raise ToolError(
                        f"Multiple .bib files ({', '.join(bibs)}); pass bib_file."
                        if bibs else "No .bib file in the project; create one with write_file first."
                    )
                existing = read_text(safe_join(repo, target)) if (repo / target).is_file() else ""
            if key in citations.bib_keys(existing):
                return f"'{key}' is already in {target}; cite it with \\cite{{{key}}}."

            def mutate(repo: Path) -> None:
                t = safe_join(repo, target)
                cur = read_text(t) if t.is_file() else ""
                sep = "" if (not cur or cur.endswith("\n\n")) else ("\n" if cur.endswith("\n") else "\n\n")
                write_text_exact(t, cur + sep + entry.rstrip("\n") + "\n")

            result = await app.apply_and_push(
                user, proj, mutate, f"Add citation {key}"
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"{result}\nAdded {key!r} to {target}. Cite it with \\cite{{{key}}}."

    @mcp.tool(title="Check citations", annotations={"title": "Check citations", "readOnlyHint": True})
    async def check_citations(project: str | None = None) -> str:
        """Check the bibliography: \\cite keys with no .bib entry (broken or invented)
        and .bib entries that are never cited."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                cited: set[str] = set()
                have: set[str] = set()
                for p in repo.rglob("*.tex"):
                    if ".git" not in p.parts:
                        cited |= citations.cite_keys(p.read_text(encoding="utf-8", errors="replace"))
                for p in repo.rglob("*.bib"):
                    if ".git" not in p.parts:
                        have |= citations.bib_keys(p.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        undefined = sorted(cited - have)
        unused = sorted(have - cited)
        lines = [f"{len(cited)} cited key(s), {len(have)} bibliography entr(ies)."]
        if undefined:
            lines.append("UNDEFINED (cited but not in any .bib, fix or add_citation): "
                         + ", ".join(undefined))
        if unused:
            lines.append("Unused .bib entries (never cited): " + ", ".join(unused))
        if not undefined and not unused:
            lines.append("All citations resolve and every entry is used.")
        return "\n".join(lines)

    @mcp.tool(title="Project statistics", annotations={"title": "Project statistics", "readOnlyHint": True})
    async def project_stats(project: str | None = None, tex: str | None = None) -> str:
        """Word counts (approximate, comments/commands stripped), TODO/FIXME markers, and
        undefined or unused \\ref labels, for trimming to journal limits and pre-submission
        checks. Counted per document (a root .tex and the files it \\input/\\includes), so a
        project with several papers gets one block per paper; tex: just that document."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                docs = [_resolve_main_tex(repo, tex)] if tex else texcompile.root_documents(repo)
                if docs:
                    blocks = [(d, paperstats.analyze(repo, paperstats.document_files(repo, d))) for d in docs]
                else:
                    blocks = [(None, paperstats.analyze(repo))]
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        lines = []
        if len(blocks) > 1:
            lines.append(f"{len(blocks)} documents in this project (counted separately):")
        for doc, a in blocks:
            head = f"{doc}: " if doc and len(blocks) > 1 else ""
            lines.append(f"{head}~{a['total']} words across {len(a['counts'])} .tex file(s):")
            lines += [f"  {f}: ~{n}" for f, n in sorted(a["counts"].items(), key=lambda x: -x[1])]
            if a["undefined_refs"]:
                lines.append("  Undefined \\ref targets: " + ", ".join(a["undefined_refs"]))
            if a["unused_labels"]:
                lines.append("  Labels never referenced: " + ", ".join(a["unused_labels"]))
        todos = sorted({t for _d, a in blocks for t in a["todos"]})
        if todos:
            lines.append("TODO markers:")
            lines += [f"  {t}" for t in todos[:40]]
        return "\n".join(lines)

    # -- Figure Studio (Pro): matplotlib figures with their source kept -------

    _FIG_SHIM = (
        "import os as _os, contextlib as _ctx\n"
        "with _ctx.suppress(FileNotFoundError):\n"
        "    _os.remove('/mnt/data/figure.pdf')\n"
        "_os.chdir('/mnt/data')\n"
    )

    @mcp.tool(title="Save an approved figure", annotations={"title": "Save an approved figure", "readOnlyHint": False, "destructiveHint": True})
    async def commit_figure(
        code: str, name: str, format: str = "png", project: str | None = None
    ):
        """Save a matplotlib figure the user has approved into their project (Pro).
        Each call is a real commit. The server runs the code in an isolated sandbox
        (matplotlib 3.8, numpy 1.26; no network, no pip, no other libraries) and
        commits both the source (figures/src/<name>.py, so the figure stays editable)
        and the rendered file (figures/<name>.pdf or .png) in one push. The code must
        save exactly one file named figure.pdf in the working directory, e.g.
        fig.savefig('figure.pdf'), and seed any randomness. format: "png" (default,
        300 dpi, what most projects use) or "pdf" (vector, for projects whose
        \\includegraphics files are PDFs). Overwrites an existing figure with the same
        name; counts as one commit toward the monthly limit."""
        try:
            user = await app.user()
            app.ensure_pro(user, "Figure Studio (creating and editing matplotlib figures)")
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            slug = figures.slugify(name)
            fmt = (format or "png").strip().lower().lstrip(".")
            if fmt not in ("pdf", "png"):
                raise ToolError("format must be 'pdf' or 'png'.")
            if not app.sessions.enabled:
                raise ToolError("Figure Studio isn't available on this server right now.")

            sess = app.sessions.session_for(user.user_id)
            res = await app.sessions.execute(sess, _FIG_SHIM + code)
            if not res.ok:
                tail = (res.stderr or res.detail or "unknown error")[-800:]
                raise ToolError(f"The figure code failed in the sandbox:\n{tail}")
            try:
                pdf = await app.sessions.download(sess, "figure.pdf")
            except SessionsError:
                have = await app.sessions.list_files(sess)
                stderr = (res.stderr or "")[-400:]
                raise ToolError(
                    "The code ran but produced no figure.pdf. It must call "
                    "savefig('figure.pdf'). Files it did produce: "
                    f"{have or 'none'}.{(' stderr: ' + stderr) if stderr else ''}"
                )
            if not pdf.startswith(b"%PDF"):
                raise ToolError("The produced figure.pdf is not a valid PDF; fix the savefig call.")

            # The committed artifact: the vector PDF itself, or a 300-dpi PNG
            # rasterized from that same PDF (identical drawing, user's format).
            artifact = pdf if fmt == "pdf" else figures.pdf_to_png(pdf, dpi=300)
            src_rel = figures.src_path(slug)
            out_rel = figures.out_path(slug, fmt)
            other_rel = figures.out_path(slug, "png" if fmt == "pdf" else "pdf")
            body = code.rstrip("\n") + "\n"
            file_body = body

            def mutate(repo: Path) -> None:
                src_t = safe_join(repo, src_rel)
                out_t = safe_join(repo, out_rel)
                src_t.parent.mkdir(parents=True, exist_ok=True)
                out_t.parent.mkdir(parents=True, exist_ok=True)
                write_text_exact(src_t, file_body)
                write_bytes_exact(out_t, artifact)
                # A format switch must not leave a stale sibling artifact behind.
                sibling = safe_join(repo, other_rel)
                if sibling.is_file():
                    sibling.unlink()

            result = await app.apply_and_push(
                user, proj, mutate, f"Figure {slug}"
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        from fastmcp.utilities.types import Image

        note = (
            f"{result}\n\nCommitted {src_rel} (editable source) and {out_rel} "
            f"({len(artifact)} bytes). Include it with:\n"
            f"\\begin{{figure}}[t]\\centering\n"
            f"  \\includegraphics[width=\\linewidth]{{{out_rel}}}\n"
            f"  \\caption{{...}}\\label{{fig:{slug}}}\n\\end{{figure}}\n"
            "Below is the exact committed artifact."
        )
        try:
            png = artifact if fmt == "png" else figures.pdf_to_png(pdf)
        except Exception:  # noqa: BLE001  (preview is best-effort)
            return note
        return [note, Image(data=png, format="png")]

    @mcp.tool(title="Save an approved TikZ diagram", annotations={"title": "Save an approved TikZ diagram", "readOnlyHint": False, "destructiveHint": True})
    async def commit_tikz(
        code: str, name: str, format: str = "png", project: str | None = None
    ):
        """Save an approved TikZ diagram into the user's project (Pro). Takes the
        tikzpicture code (a bare snippet is fine; it is wrapped in a standalone
        document with pgfplots available). The server compiles it, commits both the
        source (figures/src/<name>.tex) and the rendered file (figures/<name>.png at
        300 dpi, or .pdf), and returns the rendered image. A compile error returns the
        exact LaTeX errors. Counts as one commit."""
        try:
            user = await app.user()
            app.ensure_pro(user, "TikZ Studio (creating and editing TikZ diagrams)")
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            slug = figures.slugify(name)
            fmt = (format or "png").strip().lower().lstrip(".")
            if fmt not in ("pdf", "png"):
                raise ToolError("format must be 'png' or 'pdf'.")
            try:
                pdf = await tikz.render_pdf(code)
            except tikz.TikzError as exc:
                raise ToolError(str(exc))
            artifact = pdf if fmt == "pdf" else figures.pdf_to_png(pdf, dpi=300)
            src_rel = figures.src_path(slug, "tex")
            out_rel = figures.out_path(slug, fmt)
            other_rel = figures.out_path(slug, "png" if fmt == "pdf" else "pdf")
            body = code.rstrip("\n") + "\n"
            file_body = body

            def mutate(repo: Path) -> None:
                src_t = safe_join(repo, src_rel)
                out_t = safe_join(repo, out_rel)
                src_t.parent.mkdir(parents=True, exist_ok=True)
                out_t.parent.mkdir(parents=True, exist_ok=True)
                write_text_exact(src_t, file_body)
                write_bytes_exact(out_t, artifact)
                sibling = safe_join(repo, other_rel)
                if sibling.is_file():
                    sibling.unlink()

            result = await app.apply_and_push(
                user, proj, mutate, f"TikZ {slug}"
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        from fastmcp.utilities.types import Image

        note = (
            f"{result}\n\nCommitted {src_rel} (editable TikZ source) and {out_rel}. "
            f"Include it with \\includegraphics[width=\\linewidth]{{{out_rel}}} "
            f"and \\label{{fig:{slug}}}. Below is the rendered diagram."
        )
        try:
            png = artifact if fmt == "png" else figures.pdf_to_png(pdf)
        except Exception:  # noqa: BLE001
            return note
        return [note, Image(data=png, format="png")]

    @mcp.tool(title="List figures", annotations={"title": "List figures", "readOnlyHint": True})
    async def list_figures(project: str | None = None) -> str:
        """List the project's Figure Studio figures (Pro): each figure's slug, source
        file, and whether its rendered output exists, plus recently deleted figures
        that can still be recovered from Git history. A figure's code is in
        figures/src/<slug>.py; saving a figure again under the same name replaces it."""
        try:
            user = await app.user()
            app.ensure_pro(user, "Figure Studio (creating and editing matplotlib figures)")
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                found = figures.scan_figures(repo)
                states = {f.slug: figures.sync_state(repo, f) for f in found}
                for f in found:
                    # No header (the normal case now): judge freshness from git history.
                    if states[f.slug] == figures.UNTRACKED and f.out_exists:
                        src_c = await app.worker.last_change(proj, f.src)
                        out_c = await app.worker.last_change(proj, f.out)
                        newer = (await app.worker.is_ancestor(proj, src_c, out_c)
                                 if src_c and out_c and src_c != out_c else None)
                        states[f.slug] = figures.history_state(src_c, out_c, newer)
                raw_log = await app.worker.log_deleted(proj, figures.SRC_DIR + "/")
            live = {f.slug for f in found}
            deleted = figures.parse_deleted(raw_log, live)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if not found and not deleted:
            return ("No Figure Studio figures in this project yet. Create one: write "
                    "matplotlib code, render it for the user, then commit_figure.")
        lines = []
        if found:
            lines.append(f"{len(found)} managed figure(s) in {proj.name!r}:")
            state_msgs = {
                figures.IN_SYNC: "ok, in sync (the source code is ground truth)",
                figures.CODE_EDITED: ("source was edited since the last render; the output is "
                                      "STALE. Re-render and commit again to update it"),
                figures.ARTIFACT_REPLACED: ("output was changed after it was rendered from this "
                                            "source; the stored code may NOT be ground truth. Ask "
                                            "the user which version wins before editing"),
                figures.DIVERGED: ("both the code and the output changed independently; ask the "
                                   "user which is authoritative before touching either"),
                figures.OUTPUT_MISSING: "output missing (re-run commit_figure or commit_tikz)",
                figures.UNTRACKED: "history too old to tell whether the output matches the source",
            }
            for f in found:
                state = states.get(f.slug, figures.UNTRACKED)
                lines.append(f"- {f.slug}  (source {f.src}, output {f.out}: {state_msgs[state]})")
        if deleted:
            lines.append("Deleted figures still recoverable from git history:")
            for slug, commit in deleted.items():
                lines.append(
                    f"- {slug}  (deleted; recover the code with: git show {commit}^:{figures.src_path(slug)})"
                )
        return "\n".join(lines)

    # -- writes (metered) --------------------------------------------------

    @mcp.tool(title="Edit a file", annotations={"title": "Edit a file", "readOnlyHint": False, "destructiveHint": True})
    async def edit_file(
        path: str, old_string: str, new_string: str,
        project: str | None = None, allow_shrink: bool = False,
    ) -> str:
        """Replace one exact, unique occurrence of old_string, then commit+push.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        if old_string == new_string:
            raise ToolError("old_string and new_string are identical.")
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

        def mutate(repo: Path) -> None:
            target = safe_join(repo, path)
            content = _read_project_text(repo, path, strict=True)
            n = content.count(old_string)
            if n == 0:
                raise PathError(f"old_string not found in {path}; re-read the file."
                                + _near_miss(content, old_string))
            if n > 1:
                raise PathError(f"old_string appears {n} times in {path}; make it unique.")
            write_text_exact(target, content.replace(old_string, new_string, 1))

        try:
            result = await app.apply_and_push(
                user, proj, mutate, f"Edit {path}",
                guard_path=path, allow_shrink=allow_shrink,
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if result.startswith("Done"):
            d = _mini_diff(old_string, new_string, path)
            if d:
                result = f"{result}\n\n{d}"
        return result

    @mcp.tool(title="Write a file", annotations={"title": "Write a file", "readOnlyHint": False, "destructiveHint": True})
    async def write_file(
        path: str, content: str, project: str | None = None, allow_shrink: bool = False
    ) -> str:
        """Create a new file or overwrite an existing one, then commit and push. The file
        does not need to exist first and parent folders are created automatically
        (e.g. a new section file, .bib, or .sty).
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help.
        """
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

        def mutate(repo: Path) -> None:
            target = safe_join(repo, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            write_text_exact(target, content)

        try:
            return await app.apply_and_push(
                user, proj, mutate, f"Write {path}",
                guard_path=path, allow_shrink=allow_shrink,
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

    @mcp.tool(title="Delete a file", annotations={"title": "Delete a file", "readOnlyHint": False, "destructiveHint": True})
    async def delete_file(path: str, project: str | None = None) -> str:
        """Delete a file, then commit+push.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

        def mutate(repo: Path) -> None:
            target = safe_join(repo, path)
            if not target.exists():
                raise PathError(f"Cannot delete {path}: does not exist.")
            if target.is_dir():
                raise PathError(f"{path} is a directory.")
            target.unlink()

        try:
            return await app.apply_and_push(user, proj, mutate, f"Delete {path}")
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

    @mcp.tool(title="Upload a binary file", annotations={"title": "Upload a binary file", "readOnlyHint": False, "destructiveHint": True})
    async def upload_file(path: str, content_base64: str, project: str | None = None) -> str:
        """Add or replace a binary file (an image such as PNG, JPG or SVG, or a PDF) from base64, then
        commit and push.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help."""
        try:
            data = base64.b64decode(content_base64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"content_base64 is not valid base64: {exc}")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ToolError(f"File too large ({len(data)} bytes; limit {MAX_UPLOAD_BYTES}).")
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

        def mutate(repo: Path) -> None:
            target = safe_join(repo, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_exact(target, data)

        try:
            return await app.apply_and_push(
                user, proj, mutate, f"Upload {path} ({len(data)} bytes)"
            )
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

    @mcp.tool(title="Download a file", annotations={"title": "Download a file", "readOnlyHint": True})
    async def download_file(path: str, project: str | None = None) -> str:
        """Get a binary file (image, PDF, etc.). Files up to 48 KB come back as base64;
        larger ones as a download link for the user (valid about 15 minutes), so big
        files never flood the chat.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help.
        """
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            proj = await app.resolve_or_onboard(user, project)
            async with app.worker.open_repo(proj) as repo:
                target = safe_join(repo, path)
                if not target.is_file():
                    raise PathError(f"No such file: {path!r}.")
                size = target.stat().st_size
                if size > MAX_UPLOAD_BYTES:
                    raise ToolError(
                        f"File too large to download ({size} bytes; limit {MAX_UPLOAD_BYTES})."
                    )
                data = target.read_bytes()
            if size > INLINE_DOWNLOAD_BYTES:
                import mimetypes
                media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
                url = await app.publish_download(data, Path(path).name, media_type)
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        if size > INLINE_DOWNLOAD_BYTES:
            return (f"{path} is {size:,} bytes, too large to pass through the chat. Download link "
                    f"(valid about 15 minutes): {url}\nTo copy it into another of your projects, "
                    "use copy_file.")
        return base64.b64encode(data).decode("ascii")

    @mcp.tool(title="Copy a file to another project", annotations={"title": "Copy a file to another project", "readOnlyHint": False, "destructiveHint": True})
    async def copy_file(path: str, to_project: str, to_path: str | None = None,
                        project: str | None = None) -> str:
        """Copy a file (any type: image, PDF, .tex, .bib...) from one of the user's
        projects into another of their projects, directly on the server, as one commit
        in the destination. Replaces a file already at the destination path.
        Works on the project's Git repository (Overleaf's Git integration, GitHub, GitLab or Bitbucket); documentation: https://milatexai.com/help.

        Args:
            path: the file in the source project.
            to_project: the destination project's name or id.
            to_path: where to put it in the destination; defaults to the same path.
            project: the source project; defaults to the current one.
        """
        dest_path = to_path or path
        try:
            user = await app.user()
            await app.ensure_capacity(user)
            src = await app.resolve_or_onboard(user, project)
            dest = await app.resolve_or_onboard(user, to_project)
            if src.project_id == dest.project_id and dest_path.strip("/") == path.strip("/"):
                raise ToolError("That is the same file in the same project; give a different to_path or to_project.")
            async with app.worker.open_repo(src) as repo:
                target = safe_join(repo, path)
                if not target.is_file():
                    raise PathError(f"File not found: {path} does not exist in the project. Use list_files to see the files.")
                size = target.stat().st_size
                if size > MAX_UPLOAD_BYTES:
                    raise ToolError(f"File too large to copy ({size} bytes; limit {MAX_UPLOAD_BYTES}).")
                data = target.read_bytes()
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)

        def mutate(repo: Path) -> None:
            out = safe_join(repo, dest_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_exact(out, data)

        try:
            result = await app.apply_and_push(user, dest, mutate, f"Copy {dest_path} from {src.name}")
        except Exception as exc:  # noqa: BLE001
            raise _wrap(exc)
        return f"{result}\nCopied {path} ({size:,} bytes) from {src.name!r} to {dest_path} in {dest.name!r}."

    # -- web surface: token-out-of-chat onboarding -------------------------
    # These routes live OUTSIDE the MCP bearer auth. They self-authenticate via
    # the one-time connect code minted by start_connect, so the Overleaf token is
    # typed into a browser form (over HTTPS) instead of the chat transcript.

    # The marketing site + /account are static per process, render once, cache.
    _pages: dict[str, str] = {}

    @mcp.custom_route("/", methods=["GET"])
    async def landing(request: Request) -> Response:
        if "home" not in _pages:
            _pages["home"] = site.render_site()
        return HTMLResponse(_pages["home"])

    @mcp.custom_route("/tools", methods=["GET"])
    async def tools_hub(request: Request) -> Response:
        # Static hub page listing the free tools. Edge-cached, never wakes the container.
        if "tools_hub" not in _pages:
            _pages["tools_hub"] = site.render_tools_page()
        return HTMLResponse(_pages["tools_hub"])

    @mcp.custom_route("/privacy", methods=["GET"])
    async def privacy_page(request: Request) -> Response:
        if "privacy" not in _pages:
            _pages["privacy"] = site.render_legal_page("privacy")
        return HTMLResponse(_pages["privacy"])

    @mcp.custom_route("/help", methods=["GET"])
    async def help_page(request: Request) -> Response:
        if "help" not in _pages:
            _pages["help"] = site.render_legal_page("help")
        return HTMLResponse(_pages["help"])

    @mcp.custom_route("/terms", methods=["GET"])
    async def terms_page(request: Request) -> Response:
        if "terms" not in _pages:
            _pages["terms"] = site.render_legal_page("terms")
        return HTMLResponse(_pages["terms"])

    @mcp.custom_route("/tools/bibtex", methods=["GET"])
    async def bibtex_tool(request: Request) -> Response:
        # Static, client-side BibTeX cleaner. Edge-cached (see asgi._EDGE_CACHED),
        # so it never wakes this container, a $0 marketing surface.
        if "bibtex_tool" not in _pages:
            from . import tool_bibtex
            _pages["bibtex_tool"] = tool_bibtex.render_bibtex_tool()
        return HTMLResponse(_pages["bibtex_tool"])

    @mcp.custom_route("/tools/latex-error-finder", methods=["GET"])
    async def latexlint_tool(request: Request) -> Response:
        # Static, client-side LaTeX error finder. Edge-cached, never wakes the container.
        if "latexlint_tool" not in _pages:
            from . import tool_latexlint
            _pages["latexlint_tool"] = tool_latexlint.render_latexlint_tool()
        return HTMLResponse(_pages["latexlint_tool"])

    @mcp.custom_route("/r/{code}", methods=["GET"])
    async def invite_link(request: Request) -> Response:
        # An invite link: remember the code for 30 days, then explain the offer. A code that does not
        # exist just goes to the home page, so a typo or a made-up one gives nothing away.
        owner = None
        if pricing.referral_enabled():
            try:
                owner = await referrals.find_by_code(app.service.store, request.path_params.get("code", ""))
            except Exception:  # noqa: BLE001
                owner = None
        if owner is None:
            return RedirectResponse("/", status_code=303)
        resp = HTMLResponse(web.render_invite(pricing.REFERRAL_FRIEND_PERCENT,
                                              pricing.first_month_price(pricing.REFERRAL_FRIEND_PERCENT)))
        resp.set_cookie(REF_COOKIE, request.path_params["code"].lower(), max_age=REF_COOKIE_DAYS * 86400,
                        httponly=True, secure=app.cookie_secure, samesite="lax", path="/")
        resp.headers["cache-control"] = "no-store"
        return resp

    @mcp.custom_route("/account", methods=["GET"])
    async def account(request: Request) -> Response:
        status = request.query_params.get("status")
        user = await app.session_user(request)
        if user is None:
            return HTMLResponse(site.render_account(
                status=status, signed_in=False, billing_enabled=app.billing.enabled))
        await app.note_referral(request, user)
        projects = await app.service.store.list_projects(user.user_id)
        invite = None
        if not user.is_admin and user.plan == "pro" and pricing.referral_enabled():
            try:
                invite = {"link": referrals.link(app.base_url, await referrals.ensure_code(app.service.store, user)),
                          "earned": user.referral_rewards, "waiting": user.referral_pending}
            except Exception:  # noqa: BLE001
                invite = None
        view = {
            "email": user.email,
            "plan": "pro" if (user.is_admin or user.plan == "pro") else "free",
            "is_admin": user.is_admin,
            "has_customer": bool(user.stripe_customer_id),
            "past_due_until": (_dunning.month_day(_dunning.grace_end(user.past_due_since))
                               if user.plan == "pro" and not user.is_admin and user.past_due_since else ""),
        }
        return HTMLResponse(site.render_account(
            status=status, signed_in=True, account=view,
            billing_enabled=app.billing.enabled, has_projects=bool(projects), invite=invite,
            first_month_percent=0 if user.stripe_customer_id else pricing.offer_percent(bool(user.referred_by))))

    @mcp.custom_route("/upgrade", methods=["GET"])
    async def upgrade_page(request: Request) -> Response:
        # The address the chat messages point to. The account page has the upgrade button
        # (and asks the visitor to sign in first if needed).
        return RedirectResponse("/account", status_code=303)

    # -- website sign-in (WorkOS AuthKit) so a user can manage billing on the web
    # with the SAME account as the connector. The session cookie is signed,
    # HttpOnly, and SameSite=Lax, Lax also stops a cross-site POST from carrying
    # it, which is the CSRF guard for the billing actions below.

    @mcp.custom_route("/login", methods=["GET"])
    async def login(request: Request) -> Response:
        if not app.web_auth.enabled:
            return HTMLResponse(web.render_notice(
                "Sign-in unavailable",
                "Website sign-in isn't set up yet. You can manage billing inside "
                "Claude or ChatGPT.", icon="⚠️"), status_code=503)
        state = secrets.token_urlsafe(24)
        url = app.web_auth.authorization_url(
            redirect_uri=f"{app.base_url}/callback", state=state)
        resp = RedirectResponse(url, status_code=303)
        resp.set_cookie(STATE_COOKIE, state, max_age=1800, httponly=True,
                        secure=app.cookie_secure, samesite="lax", path="/")
        return resp

    @mcp.custom_route("/callback", methods=["GET"])
    async def callback(request: Request) -> Response:
        params = request.query_params
        if params.get("error"):
            # Don't reflect the provider's error_description (attacker-controllable
            # query text on our own domain), show a fixed message.
            return HTMLResponse(web.render_notice(
                "Sign-in failed",
                "Sign-in was cancelled or could not be completed. Please try again.",
                icon="⚠️"), status_code=400)
        code = params.get("code", "")
        state = params.get("state", "")
        cookie_state = request.cookies.get(STATE_COOKIE, "")
        if not (code and state and cookie_state
                and secrets.compare_digest(state, cookie_state)):
            return HTMLResponse(web.render_notice(
                "Sign-in expired",
                "For your security, a sign-in has to be finished within 30 minutes of starting it. "
                "Please start again.", icon="⚠️", action=("Sign in again", "/login")), status_code=400)
        try:
            user_id, email = await app.web_auth.authenticate(code)
            user_id, email = await app.account_for(app.web_issuer, user_id, email)
        except Exception:  # noqa: BLE001
            return HTMLResponse(web.render_notice(
                "Sign-in failed",
                "We couldn't complete sign-in. Please try again.", icon="⚠️"),
                status_code=502)
        signed_in = await app.service.get_or_create_user(
            user_id, email, admin_emails=app.admin_emails)
        await app.note_referral(request, signed_in)
        resp = RedirectResponse("/account", status_code=303)
        resp.set_cookie(SESSION_COOKIE, mint_session(app.cipher, user_id, email),
                        max_age=SESSION_TTL_SECONDS, httponly=True,
                        secure=app.cookie_secure, samesite="lax", path="/")
        resp.delete_cookie(STATE_COOKIE, path="/")
        return resp

    @mcp.custom_route("/logout", methods=["POST"])
    async def logout(request: Request) -> Response:
        # Only clear when a valid session is actually present. A cross-site POST
        # can't carry the SameSite=Lax session cookie, so this makes forced-logout
        # CSRF a no-op while a real (same-site) sign-out still works.
        user = await app.session_user(request)
        resp = RedirectResponse("/", status_code=303)
        if user is not None:
            resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @mcp.custom_route("/account/upgrade", methods=["POST"])
    async def account_upgrade(request: Request) -> Response:
        user = await app.session_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        if user.is_admin or user.plan == "pro":
            return RedirectResponse("/account", status_code=303)
        if not app.billing.enabled:
            return HTMLResponse(web.render_notice(
                "Billing unavailable",
                "Upgrades are briefly unavailable. Please try again soon.",
                icon="⚠️"), status_code=503)
        try:
            url, cid = await app.billing.create_checkout(user, user.stripe_customer_id)
            await app.service.set_stripe_customer(user.user_id, cid)
        except Exception:  # noqa: BLE001
            return HTMLResponse(web.render_notice(
                "Something went wrong",
                "We couldn't start checkout. Please try again.", icon="⚠️"),
                status_code=502)
        return RedirectResponse(url, status_code=303)

    @mcp.custom_route("/account/manage", methods=["POST"])
    async def account_manage(request: Request) -> Response:
        user = await app.session_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        if not user.stripe_customer_id or not app.billing.enabled:
            return RedirectResponse("/account", status_code=303)
        try:
            url = await app.billing.create_portal(user.stripe_customer_id)
        except Exception:  # noqa: BLE001
            return HTMLResponse(web.render_notice(
                "Something went wrong",
                "We couldn't open the billing portal. Please try again.",
                icon="⚠️"), status_code=502)
        return RedirectResponse(url, status_code=303)

    @mcp.custom_route("/og.svg", methods=["GET"])
    async def og_image(request: Request) -> Response:
        return Response(site.render_og_image(), media_type="image/svg+xml")

    @mcp.custom_route("/favicon.ico", methods=["GET"])
    async def favicon(request: Request) -> Response:
        return Response(site.icon_png(), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @mcp.custom_route("/email-signature-logo.png", methods=["GET"])
    async def email_signature_logo(request: Request) -> Response:
        # The wordmark in the signature of our emails (Gmail and the payment reminders).
        return Response(site.signature_logo_png(), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @mcp.custom_route("/icon.png", methods=["GET"])
    async def logo(request: Request) -> Response:
        return Response(site.logo_png(), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @mcp.custom_route("/robots.txt", methods=["GET"])
    async def robots(request: Request) -> Response:
        return Response(site.robots_txt(), media_type="text/plain")

    @mcp.custom_route("/llms.txt", methods=["GET"])
    async def llms(request: Request) -> Response:
        return Response(site.llms_txt(), media_type="text/plain")

    @mcp.custom_route(f"/{site.INDEXNOW_KEY}.txt", methods=["GET"])
    async def indexnow_key(request: Request) -> Response:
        # IndexNow ownership proof: the key file simply contains the key.
        return Response(site.INDEXNOW_KEY, media_type="text/plain")

    @mcp.custom_route("/sitemap.xml", methods=["GET"])
    async def sitemap(request: Request) -> Response:
        return Response(site.sitemap_xml(), media_type="application/xml")

    @mcp.custom_route("/health/capacity", methods=["GET"])
    async def health_capacity(request: Request) -> Response:
        # Non-sensitive: booleans only, no dollar figures. `fresh` confirms the
        # live cost/revenue signals were fetched (i.e. the managed identity works).
        snap = await app.capacity.snapshot()
        payload = {
            "gating_enabled": app.capacity.enabled,
            "free_open": snap.free_open,
            "signals_fresh": snap.fresh,
            "latex_available": bool(texcompile.tectonic_path()),
            "figure_studio": app.sessions.enabled,
        }
        return Response(json.dumps(payload), media_type="application/json")

    deep_health = DeepHealth(
        app.service.store, app.billing, workos_environments()["primary"]["domain"] or None,
        texcompile.tectonic_path,
    )

    @mcp.custom_route("/health/live", methods=["GET"])
    async def health_live(request: Request) -> Response:
        # No dependencies on purpose: answers as long as the process is up.
        return Response(json.dumps({"ok": True}), media_type="application/json",
                        headers={"cache-control": "no-store"})

    @mcp.custom_route("/health/deep", methods=["GET"])
    async def health_deep(request: Request) -> Response:
        report = await deep_health.run()
        # 503 only when something of OURS is broken; a third-party outage
        # (login provider, payments, Overleaf) is reported but is still a 200.
        return Response(json.dumps(report), media_type="application/json",
                        status_code=200 if report["ok"] else 503,
                        headers={"cache-control": "no-store"})

    @mcp.custom_route("/stripe/webhook", methods=["POST"])
    async def stripe_webhook(request: Request) -> Response:
        if not app.billing.enabled:
            return Response("billing disabled", status_code=503)
        payload = await request.body()
        sig = request.headers.get("stripe-signature", "")
        try:
            event = app.billing.parse_event(payload, sig)
        except Exception:  # noqa: BLE001  (bad signature / malformed)
            return Response("invalid signature", status_code=400)
        user_id, plan, customer_id = plan_change_from_event(event)
        if user_id and plan:
            try:
                await app.service.apply_subscription(user_id, plan, customer_id)
            except Exception:  # noqa: BLE001
                # 500 tells Stripe to retry the delivery later.
                return Response("apply failed", status_code=500)
        # A friend's first real payment starts the hold on the inviter's reward (see referrals.py).
        first = first_payment_from_event(event)
        if first:
            try:
                await referrals.on_first_payment(app.service.store, first["customer"], first["at"])
            except Exception:  # noqa: BLE001
                return Response("referral failed", status_code=500)
        if user_id and plan == "pro":
            try:
                await referrals.apply_pending(app.service.store, app.billing, user_id)
            except Exception:  # noqa: BLE001
                pass            # the six-hourly sweep applies it
        # A payment that failed starts the grace period and the first email; paying clears it.
        change = dunning_change_from_event(event)
        if change:
            try:
                store = app.service.store
                if change["action"] == "start":
                    await _dunning.on_payment_problem(store, app.mailer, change["customer"], change.get("invoice_url"),
                                                      change.get("at"), time.time())
                else:
                    await _dunning.on_paid_up(store, change["customer"])
            except Exception:  # noqa: BLE001
                return Response("dunning failed", status_code=500)
        return Response("ok", status_code=200)

    @mcp.custom_route("/dl", methods=["GET"])
    async def download(request: Request) -> Response:
        code = request.query_params.get("code", "")
        try:
            data = json.loads(app.cipher.decrypt(code, ttl=900))
            assert data.get("k") == "dl"
            fname = os.path.basename(str(data["f"]))
            file_key = data.get("x")
            shown = os.path.basename(str(data.get("n") or "arxiv-submission.zip")).replace('"', "")
            media_type = str(data.get("t") or "application/zip")
        except Exception:  # noqa: BLE001
            return HTMLResponse(web.render_notice(
                "Link expired", "This download link is invalid or has expired. "
                "Run arxiv_export again for a fresh one.", icon="⏰"), status_code=400)
        try:
            data = await app.service.store.get_download(fname)
            if data is not None and file_key:
                data = Fernet(file_key.encode()).decrypt(data)
        except Exception:  # noqa: BLE001
            data = None
        if data is None:
            return HTMLResponse(web.render_notice(
                "Bundle gone", "This bundle is no longer available. "
                "Run arxiv_export again.", icon="⏰"), status_code=410)
        return Response(data, media_type=media_type, headers={
            "content-disposition": f'attachment; filename="{shown}"',
            "cache-control": "no-store", "x-content-type-options": "nosniff"})

    def _verified(request_code: str):
        """Return (user_id, email) for a valid capability code, else None. Codes
        are valid for their TTL and reusable within it, the manage/token forms
        submit several times per session."""
        try:
            return verify_connect_code(app.cipher, request_code)
        except ConnectCodeError:
            return None

    def _expired() -> Response:
        return HTMLResponse(
            web.render_notice(
                "Link expired",
                "This link is invalid or has expired. Ask MiLatexAI for a fresh "
                "one (start_connect / manage_projects / change_token).",
                icon="⏰",
            ),
            status_code=400,
        )

    def _form_fields(body: bytes):
        fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        return lambda key: (fields.get(key) or [""])[0].strip()

    # -- onboarding: token + first project ---------------------------------

    @mcp.custom_route("/connect", methods=["GET"])
    async def connect_page(request: Request) -> Response:
        ident = _verified(request.query_params.get("code", ""))
        if ident is None:
            return _expired()
        user_id, email = ident
        # If the account already has a saved token, this is an "add another
        # project" case, render the form WITHOUT the token field.
        who = await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)
        await app.note_referral(request, who)
        has = await app.service.has_token(user_id)
        return HTMLResponse(
            web.render_connect_form(request.query_params["code"], email=email, has_token=has,
                                    ask_source=not has)
        )

    @mcp.custom_route("/connect", methods=["POST"])
    async def connect_submit(request: Request) -> Response:
        field = _form_fields(await request.body())
        code, overleaf_url, token = field("code"), field("overleaf_url"), field("token")
        name = field("name") or None
        source = field("source")
        ident = _verified(code)
        if ident is None:
            return _expired()
        user_id, email = ident
        who = await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)
        await app.note_referral(request, who)
        has = await app.service.has_token(user_id)

        def form_error(msg: str, status: int = 400) -> Response:
            return HTMLResponse(
                web.render_connect_form(code, overleaf_url=overleaf_url,
                                        name=name or "", email=email, error=msg, has_token=has,
                                        ask_source=not has, source=source),
                status_code=status,
            )

        if not overleaf_url:
            return form_error("Please provide your project link.")
        if not token and not has:
            return form_error("Please provide both your project link and Git token.")
        try:
            if token:
                # First connection, or the user is (re)setting the account token here.
                proj = await app.service.connect_project(user_id, overleaf_url, token, name)
            else:
                # Returning user: reuse the saved account token, no re-entry needed.
                proj = await app.service.add_project(user_id, overleaf_url, name)
        except AlreadyConnected as exc:
            return HTMLResponse(web.render_notice("Already connected", str(exc), icon="✅"))
        except (LimitExceeded, ProjectNotConnected, ServiceError) as exc:
            return form_error(str(exc))
        except Exception:  # noqa: BLE001
            return form_error("Something went wrong connecting the project. Please try again.", status=500)
        if not has:   # the first connection is the only time the question is asked
            await app.service.record_signup_source(source, time.strftime("%Y-%m", time.gmtime()))
        offer = (0 if (who.plan == "pro" or who.is_admin or who.stripe_customer_id)
                 else pricing.offer_percent(bool(who.referred_by)))
        return HTMLResponse(web.render_success(proj.name, proj.project_id, offer_percent=offer))

    # -- manage the list of projects (add / remove, no token) --------------

    @mcp.custom_route("/projects", methods=["GET"])
    async def projects_page(request: Request) -> Response:
        ident = _verified(request.query_params.get("code", ""))
        if ident is None:
            return _expired()
        user_id, email = ident
        await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)
        projects = await app.service.store.list_projects(user_id)
        states = await app.service.project_states(user_id)
        return HTMLResponse(web.render_manage_projects(request.query_params["code"], projects,
                                                       email=email, states=states))

    @mcp.custom_route("/projects", methods=["POST"])
    async def projects_submit(request: Request) -> Response:
        field = _form_fields(await request.body())
        code, action = field("code"), field("action")
        ident = _verified(code)
        if ident is None:
            return _expired()
        user_id, email = ident
        await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)

        async def show(error: str | None = None, status: int = 200) -> Response:
            projects = await app.service.store.list_projects(user_id)
            states = await app.service.project_states(user_id)
            return HTMLResponse(
                web.render_manage_projects(code, projects, email=email, error=error, states=states),
                status_code=status,
            )

        try:
            if action == "add":
                url = field("overleaf_url")
                if not url:
                    return await show("Please provide the project link.", 400)
                await app.service.add_project(
                    user_id, url, field("name") or None, token=field("token") or None
                )
            elif action == "remove":
                await app.service.store.delete_project(user_id, field("project_id"))
                await app.forget_local(user_id, field("project_id"))
            elif action == "activate":
                await app.service.set_active_project(user_id, field("project_id"))
            elif action == "set_token":
                await app.service.update_project_token(user_id, field("project_id"), field("token"))
            else:
                return await show("Unknown action.", 400)
        except AlreadyConnected as exc:
            return await show(str(exc))
        except (LimitExceeded, ProjectNotConnected, ServiceError) as exc:
            return await show(str(exc), 400)
        except Exception:  # noqa: BLE001
            return await show("Something went wrong. Please try again.", 500)
        return await show()

    # -- change / revoke the Overleaf token --------------------------------

    @mcp.custom_route("/token", methods=["GET"])
    async def token_page(request: Request) -> Response:
        ident = _verified(request.query_params.get("code", ""))
        if ident is None:
            return _expired()
        user_id, email = ident
        await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)
        has = await app.service.has_token(user_id)
        return HTMLResponse(web.render_token_form(request.query_params["code"], has, email=email))

    @mcp.custom_route("/token", methods=["POST"])
    async def token_submit(request: Request) -> Response:
        field = _form_fields(await request.body())
        code, action = field("code"), field("action")
        ident = _verified(code)
        if ident is None:
            return _expired()
        user_id, email = ident
        await app.service.get_or_create_user(user_id, email, admin_emails=app.admin_emails)
        try:
            if action == "set":
                await app.service.set_token(user_id, field("token"))
                return HTMLResponse(web.render_notice(
                    "Token saved", "Your Overleaf token is updated. You can close "
                    "this tab and go back to your assistant.", icon="✅"))
            if action == "revoke":
                await app.service.revoke_token(user_id)
                return HTMLResponse(web.render_notice(
                    "Token revoked", "The AI's access is removed until you add a "
                    "token again.", icon="🔒"))
        except ServiceError as exc:
            has = await app.service.has_token(user_id)
            return HTMLResponse(web.render_token_form(code, has, email=email, error=str(exc)), status_code=400)
        return HTMLResponse(web.render_notice("Unknown action", "Please try again.", icon="⚠️"), status_code=400)

    return mcp


def _admin_emails_from_env() -> tuple[str, ...]:
    raw = os.environ.get("LEAFBRIDGE_ADMIN_EMAILS", "")
    return tuple(e.strip() for e in raw.split(",") if e.strip())
