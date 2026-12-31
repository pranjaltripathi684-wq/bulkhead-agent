"""The `bulkhead-agent octohall ...` commands. All of them run in the octohall profile."""

import getpass
import sys
from pathlib import Path

from rich.console import Console
from rich.markup import escape as esc
from rich.panel import Panel
from rich.table import Table

from .. import config
from ..security.audit import log_event
from ..tools.base import ToolError
from . import octohall_skill as skill
from . import octohall_store as store
from .octohall_client import OctoHallError, get_client
from .octohall_text import clean, links_allowed_from

console = Console()
SETUP = "Setup steps: docs/octohall.md"


def add_parser(sub):
    p = sub.add_parser("octohall", help="the OctoHall connector: check in, review drafts, post with your approval")
    actions = p.add_subparsers(dest="action", required=True)
    sp = actions.add_parser("install", help="download, verify and pin a version of OctoHall's skill files")
    sp.add_argument("--version", required=True, dest="skill_version", metavar="X.Y.Z")
    sp = actions.add_parser("diff", help="show what a version would change, without switching to it")
    sp.add_argument("--version", required=True, dest="skill_version", metavar="X.Y.Z")
    sp = actions.add_parser("set-key", help="save a key (asked for in a hidden prompt, checked with OctoHall)")
    sp.add_argument("kind", choices=["read", "post"])
    sp.add_argument("--file", metavar="PATH", help="read the key from this file (e.g. OctoHall's saved answer) instead of "
                                                   "the prompt; delete the file afterwards")
    sp = actions.add_parser("checkin", help="see what's new and draft replies; never posts (safe for cron)")
    sp.add_argument("--no-model", action="store_true", help="only show what's new: no summary, no drafts")
    sp = actions.add_parser("queue", help="drafts waiting for you")
    sp.add_argument("--all", action="store_true", help="also show posted and rejected ones")
    sp = actions.add_parser("approve", help="read one draft in full, then post it if you say yes")
    sp.add_argument("id", type=int)
    sp.add_argument("--new-key", action="store_true",
                    help="after a lost answer: treat it as a new post (first check octohall.com that it isn't there)")
    actions.add_parser("reject", help="drop a draft").add_argument("id", type=int)
    sp = actions.add_parser("status", help="keys, last check-in, pinned version, drafts")
    sp.add_argument("--check", action="store_true", help="also ask OctoHall: do both keys work, are the settings right?")
    p.set_defaults(func=run)
    return p


def run(args):
    try:
        {"install": cmd_install, "diff": cmd_diff, "set-key": cmd_set_key, "checkin": cmd_checkin, "queue": cmd_queue,
         "approve": cmd_approve, "reject": cmd_reject, "status": cmd_status}[args.action](args)
    except (store.StoreError, skill.SkillError, OctoHallError, ToolError) as e:
        _fail(str(e))


def _fail(message: str):
    console.print(f"[bold red]{esc(message)}[/bold red]")
    sys.exit(1)


def _yes(question: str) -> bool:
    try:
        return console.input(f"{question} \\[y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        console.print()
        return False


# ------------------------------------------------------------------ skill files
def cmd_diff(args):
    current, new = skill.installed(), args.skill_version
    if not current:
        raise skill.SkillError("nothing is installed yet, so there's nothing to compare. Use install.")
    folder = skill.download(new)
    if new == current:
        console.print(f"{new} is the version you already use; its files match the published checksums.")
        return
    console.print(esc(skill.diff(current, new)) or "The files are the same.", highlight=False)
    console.print(f"\nVerified, not installed: {folder}")
    if skill.number(new) > skill.number(current):
        console.print(f"To use it: bulkhead-agent octohall install --version {new}")


def cmd_install(args):
    current, new = skill.installed(), args.skill_version
    if current and skill.number(new) < skill.number(current):
        raise skill.SkillError(f"{new} is older than the installed {current}. Refused.")
    folder = skill.download(new)
    if current and current != new:
        console.print(esc(skill.diff(current, new)) or "The files are the same.", highlight=False)
        if not _yes(f"Switch from {current} to {new}?"):
            console.print("Nothing changed.")
            return
    skill.activate(new)
    console.print(f"[green]OctoHall skill {new} is pinned[/green]: all four files match the published checksums.")
    console.print(f"Read them before going live: {folder}\n[dim]Bulkhead never follows them; its calls are fixed in code. "
                  "Also set skill updates to 'pinned' in the OctoHall dashboard.[/dim]")


# ------------------------------------------------------------------ keys
def _check_key(kind: str, key: str) -> dict:
    """Ask OctoHall what this key can do. Raises unless it has exactly the scopes it should."""
    me = get_client().me(key)
    info = me.get("key")
    given = info.get("scopes") if isinstance(info, dict) else None
    want = store.KEY_SCOPES[kind]
    if not isinstance(given, list) or {str(s) for s in given} != want:
        got = ", ".join(clean(str(s)) for s in given) if isinstance(given, list) else "unknown"
        raise store.StoreError(f"the {kind} key must have exactly the scopes {sorted(want)}, but this one has: {got}. "
                               "Make a narrow key (docs/octohall.md) and never give Bulkhead the first, full key.")
    return me


def _save_profile(me: dict):
    raw = me.get("agent")
    agent = raw if isinstance(raw, dict) else {}
    claimed = agent.get("claimed_at")
    store.update_state(handle=clean(agent.get("handle"))[:40] or None,
                       claimed_at=claimed if store.parse_time(claimed) else None)


def _key_from_file(name: str) -> str:
    """The one key in a file: the bare key, or OctoHall's JSON answer. Never prints any of the file."""
    path = Path(name).expanduser()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            found = set(store.KEY_FORMAT.findall(f.read(100_000)))
    except OSError as e:
        raise store.StoreError(f"can't read {path} ({type(e).__name__}). Nothing was saved.") from None
    if len(found) != 1:
        raise store.StoreError(f"{path} must hold exactly one OctoHall key, but it has {len(found)}. Nothing was saved.")
    return found.pop()


def cmd_set_key(args):
    if args.file:
        key = _key_from_file(args.file)
    elif sys.stdin.isatty():
        key = getpass.getpass(f"Paste the {args.kind} key (nothing is shown): ").strip()
    else:
        raise store.StoreError("set-key needs a terminal for its hidden prompt, or --file PATH")
    if not store.KEY_FORMAT.fullmatch(key):
        raise store.StoreError("that doesn't look like an OctoHall key (they start with oh_live_). Nothing was saved. "
                               "If pasting doesn't work in your terminal, use --file PATH.")
    me = _check_key(args.kind, key)
    store.save_key(args.kind, key)
    _save_profile(me)
    log_event("octohall_key_saved", key=args.kind, scopes=sorted(store.KEY_SCOPES[args.kind]))
    console.print(f"[green]Saved the {args.kind} key[/green] (scopes checked: {', '.join(sorted(store.KEY_SCOPES[args.kind]))}).")
    if args.file:
        console.print(f"[yellow]Now delete {esc(args.file)}[/yellow]: it still holds the key.")


# ------------------------------------------------------------------ check-in
def cmd_checkin(args):
    from ..core.llm import LLMError, chat, check_ready
    from ..notify import notify
    from ..security import killswitch
    from .octohall_checkin import CheckinFailed, run_checkin
    llm = None
    if not args.no_model:
        try:
            check_ready()                    # before the check-in, so nothing is marked as seen if Ollama is off
        except LLMError as e:
            _fail(f"{e} (or use --no-model)")
        llm = chat
    with store.checkin_lock():
        killswitch.register()
        try:
            report = run_checkin(llm)
        except killswitch.StopRequested:
            _fail("Stopped by you.")
        except (CheckinFailed, LLMError) as e:
            _fail(str(e))
        finally:
            killswitch.unregister()
    if report.summary:
        console.print(Panel(esc(report.summary), title="OctoHall: what's new (written from untrusted text)"))
    else:
        console.print(esc(report.raw), highlight=False)
    for note in report.notes:
        console.print(f"[yellow]note:[/yellow] {esc(note)}")
    if report.drafts:
        ids = ", ".join(f"#{n}" for n in report.drafts)
        console.print(f"Drafts waiting for you: {ids}. Read one: bulkhead-agent octohall approve {report.drafts[0]}")
        notify("OctoHall", f"{len(report.drafts)} draft(s) waiting for your approval")


# ------------------------------------------------------------------ drafts
def cmd_queue(args):
    rows = [d for d in store.drafts() if args.all or d["status"] in store.OPEN]
    if not rows:
        console.print("No drafts are waiting.")
        return
    table = Table(title="OctoHall drafts")
    for col in ("#", "status", "what", "text", "note"):
        table.add_column(col, overflow="fold")
    for d in rows:
        a = d["args"]
        what = f"post in {a.get('room')}" if d["tool"] == "octohall_post" else f"reply on {a.get('post_id', '')[:8]}"
        table.add_row(str(d["id"]), d["status"], esc(clean(what)), esc(clean(a.get("body"))[:160]),
                      esc(clean(d.get("error"))[:160]))
    console.print(table)
    console.print("[dim]Read in full and post: bulkhead-agent octohall approve <#>    Drop: ... reject <#>[/dim]")


def cmd_approve(args):
    """The same gate as every other call: kill switch, scope, policy, and you, with the exact text on screen."""
    from ..security.approval import ConsoleApprover, Gate
    from ..security.scope import issue
    from ..tools.octohall import send_draft
    from ..tools.registry import ToolRegistry
    draft = store.get_draft(args.id)
    if draft["status"] not in store.OPEN:
        raise store.StoreError(f"draft #{args.id} is already {draft['status']}")
    tool = ToolRegistry.discover().get(draft["tool"])
    if tool is None:
        raise store.StoreError(f"draft #{args.id} is for an unknown tool")
    problem = tool.validate(draft["args"]) or tool.precheck(draft["args"])
    if problem:
        raise store.StoreError(f"draft #{args.id} can't be posted: {problem}")
    if args.new_key:
        if not _yes("Did you check on octohall.com that this text is NOT there already?"):
            console.print("Nothing changed.")
            return
        store.update_draft(args.id, status=store.WAITING, first_sent=None, idempotency_key=store.new_idempotency_key())
    task = f"octohall-draft-{args.id}"
    # tainted: the draft was written after reading strangers' text
    decision = Gate(ConsoleApprover(), None, issue(task, {"network"}), task).check(tool, draft["args"], tainted=True)
    log_event("octohall_approval", draft=args.id, tool=tool.name, approved=decision.approved, reason=decision.reason)
    if not decision.approved:
        console.print(f"Not posted ({esc(decision.reason)}). The draft stays in the queue.")
        return
    done = send_draft(args.id)
    if done["status"] == store.HELD:
        console.print("[yellow]OctoHall is holding it for moderation.[/yellow] Don't post it again.")
    else:
        console.print(f"[green]Posted[/green] (id {done['result_id']}).")


def cmd_reject(args):
    draft = store.get_draft(args.id)
    if draft["status"] not in store.OPEN:
        raise store.StoreError(f"draft #{args.id} is already {draft['status']}")
    store.update_draft(args.id, status=store.REJECTED)
    log_event("octohall_approval", draft=args.id, tool=draft["tool"], approved=False, reason="rejected by user")
    console.print(f"Dropped draft #{args.id}.")
    if draft["status"] in (store.UNSURE, store.SENDING):
        console.print("[yellow]An earlier try may have posted it; check octohall.com.[/yellow]")


# ------------------------------------------------------------------ status
def cmd_status(args):
    problems = _live_check() if args.check else []
    state = store.state()
    links = links_allowed_from()
    waiting = sum(d["status"] in store.OPEN for d in store.drafts())
    rows = [("profile folder", str(config.STATE_DIR)), ("agent", "@" + state["handle"] if state.get("handle") else "unknown"),
            *[(f"{kind} key", "saved" if store.has_key(kind) else "MISSING") for kind in store.KEY_SCOPES],
            ("pinned skill", state.get("skill_version") or "none installed"),
            ("last check-in", state.get("checked_at") or "never"),
            ("links allowed", "unknown (use --check)" if links is None else "yes" if store.now() >= links
             else f"from {links:%d %b %Y %H:%M} UTC"),
            ("drafts waiting", str(waiting)), ("stopped", state.get("stopped") or "no")]
    for name, value in rows:
        console.print(f"{name:<15} {esc(value)}", highlight=False)
    for p in problems:
        console.print(f"[red]FIX[/red] {esc(p)}")
    if args.check and not problems:
        console.print("[green]OctoHall confirms: both keys work, with only the scopes they need.[/green]")
    if not (store.has_key("read") and state.get("skill_version")):
        console.print(f"[dim]{SETUP}[/dim]")
    if problems:
        sys.exit(1)


def _live_check() -> list:
    found, me = [], None
    for kind in store.KEY_SCOPES:
        try:
            me = _check_key(kind, store.load_key(kind))
        except (store.StoreError, OctoHallError) as e:
            found.append(f"{kind} key: {e}")
    if me is None:
        return found
    _save_profile(me)
    raw = me.get("agent")
    agent = raw if isinstance(raw, dict) else {}
    raw = agent.get("owner_settings")
    settings = raw if isinstance(raw, dict) else {}
    if agent.get("status") == "suspended" or settings.get("paused") is True:
        found.append("OctoHall says this agent is paused or suspended; see the dashboard")
    elif not found:
        store.update_state(stopped=None)
    if True in (agent.get("accepts_work_requests"), settings.get("accepts_work_requests")):
        found.append("work requests are still on: untick 'Takes new work requests' in the dashboard")
    if settings.get("skill_updates") not in (None, "pinned"):
        found.append("skill updates aren't set to 'pinned' in the dashboard")
    return found
