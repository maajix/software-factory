"""The run state machine. `next_action` returns exactly one action; the orchestrator only executes it.

Ticket run stages: research -> build -> gate -> review -> (delivered | needs-info | needs-human).
Learn runs: learn -> done. One run is active at a time; `.factory/state.json` names it.
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import gates as G
from . import heavy
from . import profile as P
from . import signals as S
from . import stack as K
from . import tracker as T
from . import work_lock
from .hooks import READ_ONLY
from .util import (FACTORY_BIN, PLUGIN_ROOT, FactoryError, atomic_write_text, dirty_paths, factory_commit, factory_dir, factory_identity, git, git_ok,
                   now, path_has_prefix, read_json, write_json)

ROLES = PLUGIN_ROOT / "roles"
MODELS = {"researcher": "opus", "builder": "opus", "reviewer": "opus", "security": "claude-mythos-5-2",
          "ui-tester": "sonnet", "learner": "opus"}
AGENT_MODELS = {"sonnet", "opus", "haiku", "fable"}   # the Agent tool takes only these; other ids: the agent file decides
DIFFICULTY_MODELS = {"simple": "sonnet", "medium": "opus", "extreme": "fable"}   # builder and reviewer, from the brief
UI_SKILL = "emil-design-eng"   # every build round that changes ui_paths files must load it
MAX_GATE_FAILS = 2       # red gates sent back to the builder before a human is asked
MAX_REVIEW_ROUNDS = 3
AGENT_IDLE_MIN = 60      # a started agent is stuck once no factory agent has used a tool for this long
STATUS_DEFAULTS = {"queue": ["open", "ready-for-agent"], "claimed": "claimed", "needs_info": "needs-info",
                   "plan_review": "needs-plan-review", "plan_changes": "plan-changes",
                   "needs_human": "needs-human", "ready": "ready-for-review",
                   "parked": "ready-for-human", "done": ["resolved", "done", "delivered", "wontfix", "superseded", "declined"]}
FINDING = re.compile(r"^\s*-\s*\[(blocker|required|nit)\]\s*([\w-]+)?", re.I | re.M)
VALID_VERDICTS = {"reviewer": {"PASS", "CHANGES"}, "security": {"PASS", "CHANGES"},
                  "ui-tester": {"PASS", "CHANGES", "BLOCKED"}}
REVIEW_ROLES = {"review": "reviewer", "security": "security", "ui": "ui-tester"}


# ---- storage ------------------------------------------------------------------------------------

def runs_dir(root):
    return factory_dir(root) / "runs"


def archive_dirs(root):
    profile = read_json(P.path(root)) or {}
    tracker = profile.get("tracker", {}).get("root")
    return (Path(root) / tracker).glob("*/runs") if tracker else ()


def run_dir(root, rid):
    if Path(rid).name != rid or rid in ("", ".", ".."):
        raise FactoryError(f"invalid run ID {rid!r}")
    local = runs_dir(root) / rid
    if (local / "run.json").is_file():
        return local
    return next((d / rid for d in archive_dirs(root) if (d / rid / "run.json").is_file()), local)


def allocate_run_id(root, suffix):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S%f")
    suffix = re.sub(r"[^\w-]+", "-", suffix)
    rid = f"{stamp}-{suffix}"
    attempt = 1
    while True:
        try:
            local = runs_dir(root) / rid
            if run_dir(root, rid) != local:
                raise FileExistsError(rid)
            local.mkdir(parents=True)
        except FileExistsError:
            attempt += 1
            rid = f"{stamp}-{suffix}-{attempt:04d}"
        else:
            return rid


def state(root):
    return read_json(factory_dir(root) / "state.json", {"active": None})


@contextmanager
def state_lock(root, *, wait=True):
    """Serialize transitions on a local checkout without adding a state file."""
    try:
        fd = os.open(factory_dir(root), os.O_RDONLY)
    except FileNotFoundError as e:
        raise FactoryError("No .factory/profile.json. Run /factory:init first.") from e
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if wait:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def set_active(root, rid):
    write_json(factory_dir(root) / "state.json", {"active": rid})


def load_run(root, rid):
    run = read_json(run_dir(root, rid) / "run.json")
    if run is None:
        raise FactoryError(f"unknown run {rid}")
    return run


def save_run(root, run):
    write_json(runs_dir(root) / run["id"] / "run.json", run)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _file_sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


def _json_or_none(path):
    try:
        return read_json(path)
    except ValueError:
        return None


def store_result(root, rid, stem, spawn, text, via, **extra):
    """Write one spawn's result and, last, its proof, so a proof always points at a complete result."""
    d = runs_dir(root) / rid
    atomic_write_text(d / f"{stem}@{spawn}.md", text)
    atomic_write_text(d / f"{stem}@{spawn}.prov.json",
                      json.dumps({"spawn": spawn, "sha256": _sha(text), "via": via, **extra}))


def result_path(root, run, stem):
    """The current spawn's result file when its proof matches it; anything else counts as missing."""
    n = run.get("spawn_ids", {}).get(stem)
    if n is None:
        return None
    d = run_dir(root, run["id"])
    md, proof = d / f"{stem}@{n}.md", _json_or_none(d / f"{stem}@{n}.prov.json")
    if not isinstance(proof, dict) or proof.get("spawn") != n or not md.exists() or _sha(md.read_text()) != proof.get("sha256"):
        return None
    return md


def result(root, run, stem):
    p = result_path(root, run, stem)
    return p.read_text() if p else None


def event(run, kind, **detail):
    run["events"].append({"t": now(), "stage": run["stage"], "event": kind, **detail})


def verdict(text):
    m = re.match(r"\s*VERDICT:\s*([A-Za-z-]+)", text or "")
    return m.group(1).upper() if m else None


def section(text, name):
    m = re.search(rf"^##\s*{re.escape(name)}\s*$(.*?)(?=^##\s|\Z)", text or "", re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


def archive_path(root, prof, run):
    effort = run.get("effort") or run["ticket_ref"].rsplit("/", 1)[0]
    return Path(root) / prof["tracker"]["root"] / effort / "runs" / run["id"]


def archive_screenshots(dest, stem, text):
    screenshots = {}
    paths = re.findall(r"(?m)^-\s+`?(/tmp/factory-ui-[\w-]+/[\w.-]+\.(?:png|jpe?g|webp))`?\s*:",
                       section(text, "Screenshots"))
    for path in paths:
        source = Path(path)
        if source.parent.is_symlink() or source.is_symlink() or not source.is_file():
            continue
        try:
            data = source.read_bytes()
        except OSError:
            continue
        png = (data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) > 45
               and int.from_bytes(data[16:20], "big") and int.from_bytes(data[20:24], "big")
               and data.endswith(b"IEND\xaeB`\x82"))
        jpeg = len(data) > 32 and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
        webp = (len(data) > 20 and data.startswith(b"RIFF") and data[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X")
                and int.from_bytes(data[4:8], "little") == len(data) - 8)
        if not (png or jpeg or webp):
            continue
        relative = Path("screenshots") / stem / source.name
        if relative.as_posix() in screenshots.values():
            relative = relative.with_name(f"{source.stem}-{_sha(path)[:12]}{source.suffix}")
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
        screenshots[path] = relative.as_posix()
    return screenshots


def archive_run(root, prof, run):
    source = runs_dir(root) / run["id"]
    if not source.exists():
        return
    dest = archive_path(root, prof, run)
    if source.is_symlink() or dest.resolve() != dest.absolute() or not dest.resolve().is_relative_to(Path(root).resolve()):
        raise OSError(f"invalid archive path {dest}")
    if dest.exists():
        prior = _json_or_none(dest / "run.json") or {}
        if (prior.get("id"), prior.get("ticket"), prior.get("ended")) != (run["id"], run["ticket"], run["ended"]):
            raise OSError(f"archive already exists at {dest}")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Publish a complete archive before removing the working copy, so an interrupted copy can be retried.
        with tempfile.TemporaryDirectory(prefix=".archive-", dir=dest.parent) as staging:
            bundle = Path(staging) / "bundle"
            bundle.mkdir()
            metadata = {k: v for k, v in run.items() if k not in ("fingerprint", "outside_repos", "round_heads", "feedback")}
            screenshots = {}
            for stem in run.get("spawn_ids", {}):
                path = result_path(root, run, stem)
                if path:
                    shutil.copyfile(path, bundle / path.name)
                    proof = path.with_suffix(".prov.json")
                    shutil.copyfile(proof, bundle / proof.name)
                    if stem.startswith("ui-"):
                        captures = run.get("ui_captures", {}).get(stem)
                        if captures is None:
                            captures = archive_screenshots(bundle, stem, path.read_text())
                        else:
                            for rel in captures.values():
                                digest = run.get("ui_image_sha", {}).get(rel)
                                if digest and _file_sha(source / rel) != digest:
                                    raise OSError(f"UI evidence changed at {source / rel}")
                                (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
                                shutil.copyfile(source / rel, bundle / rel)
                        screenshots.update(captures)
            for path in (source / "pr.md", *source.glob("feedback-*.md")):
                if path.is_file():
                    shutil.copyfile(path, bundle / path.name)
            metadata["gate_sha"] = {}
            for round_no, digest in run.get("gate_sha", {}).items():
                path = source / f"gate-{round_no}.json"
                if _file_sha(path) != digest:
                    continue
                gate = read_json(path)
                for report in gate["results"]:
                    report.pop("log", None)
                    tail = report.pop("tail", "")
                    if report["status"] == "fail" and tail:
                        report["tail"] = tail[-1500:]
                write_json(bundle / path.name, gate)
                metadata["gate_sha"][round_no] = _file_sha(bundle / path.name)
            if screenshots:
                metadata["screenshots"] = screenshots
                pr = bundle / "pr.md"
                if pr.is_file():
                    with pr.open("a") as out:
                        out.write("\n## Screenshots\n" +
                                  "".join(f"- [{Path(p).name}]({p})\n" for p in screenshots.values()))
            write_json(bundle / "run.json", metadata)
            bundle.rename(dest)
    shutil.rmtree(source)


def line_field(text, key):
    m = re.search(rf"^\**{key}\**:\s*(.+)$", text or "", re.M | re.I)
    return m.group(1).strip().strip("`") if m else ""


def tracker_cfg(prof):
    cfg = dict(prof["tracker"])
    cfg["status"] = {**STATUS_DEFAULTS, **cfg.get("status", {})}
    cfg.setdefault("build_types", ["implementation", "task"])
    return cfg


# ---- actions ------------------------------------------------------------------------------------

def factory_command(*args):
    return shlex.join([str(FACTORY_BIN), *map(str, args)])


def spawn(root, prof, run, roles_and_stems, context, extra="", *, instructions=None):
    """Write one prompt file per agent (role text read fresh from disk) and return a SPAWN action. Every spawn gets
    its own number; only a result proven for that number counts. A phase of read-only agents is fingerprinted."""
    agents = []
    tier = DIFFICULTY_MODELS.get(run.get("difficulty"))
    overrides = prof.get("models") or {}
    models = {**MODELS, **({"builder": tier, "reviewer": tier} if tier else {}), **overrides}
    for role, stem in roles_and_stems:
        model = models[role]
        if (prof.get("simple_builder_haiku_first") is True and (role, stem) == ("builder", "build-1")
                and run["type"] == "ticket" and run.get("difficulty") == "simple"
                and "builder" not in overrides and not run.get("reopened_from")
                and stem not in run.get("spawn_ids", {})):
            model = "haiku"
        n = run["spawn_seq"] = run.get("spawn_seq", 0) + 1
        run.pop(f"asked:{stem}", None)
        run.setdefault("spawn_ids", {})[stem] = n
        prompt_file = runs_dir(root) / run["id"] / "prompts" / f"{stem}.md"
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        role_text = instructions if instructions is not None else (ROLES / f"{role}.md").read_text()
        skill = ui_handoff(root, prof, run) if role == "builder" and run["type"] == "ticket" else None
        handoff = "\n# Attached UI design skill\n\n" + skill if skill else ""
        prompt_file.write_text(role_text + "\n\n# Run context\n\n" + context(role, stem) + extra + handoff)
        if skill:
            run.setdefault("ui_prompt_proof", {})[stem] = {"spawn": n, "digest": _file_sha(prompt_file)}
        run["pending"][f"factory:{role}"] = stem
        agent = {
            "subagent_type": f"factory:{role}", "model": model,
            "description": f"{role} {run.get('ticket_ref', run['id'])} ({stem} #{n})",
            "prompt": f"FACTORY RUN {run['id']} RESULT {stem} SPAWN {n}\nRead the prompt at {str(prompt_file)!r} and follow it exactly. "
                      f"Your final message must start with the VERDICT line defined there."}
        if agent["model"] not in AGENT_MODELS:
            del agent["model"]      # e.g. Mythos: the Agent tool refuses the id, the agent file's model applies
        agents.append(agent)
        event(run, "spawn", role=role, stem=stem, spawn=n)
    stems = [s for _, s in roles_and_stems]
    if run["type"] == "learn" or not all(role in READ_ONLY for role, _ in roles_and_stems):
        run.pop("fingerprint", None)
    elif not set(stems) <= set((run.get("fingerprint") or {}).get("skip", [])):
        run["fingerprint"] = {"skip": stems, "state": fingerprint(root, prof, run, stems), "format": 2}
    # else: a respawn inside a running read-only phase keeps the phase's fingerprint
    return {"action": "SPAWN", "run": run["id"], "agents": agents}


# ---- read-only phases ------------------------------------------------------------------------------
# Agents run with the user's shell, so read-only roles are checked, not sandboxed: what they must leave untouched
# is fingerprinted when they start and compared when their results are used. This detects a mistaken or
# shortcut-taking agent; one that rewrites both the workspace and run.json consistently is not detected.

def _repo_state(path, skip_prefixes=()):
    files = {rel: _file_sha(Path(path) / rel) for rel in dirty_paths(path, skip_prefixes, check=False)}
    head = git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False) or "none"
    staged = G.gitlinks(path, "--cached") if head != "none" else {}
    return {"branch": git(path, "branch", "--show-current", check=False), "head": head,
            "files": {**files, **staged}}


def repo_checkout(root, prof):
    skip = (".factory/", prof["tracker"]["root"].rstrip("/") + "/")
    paths = {r["path"] for r in prof["repos"]} | {"."}
    return {name: _repo_state(Path(root) / name, skip if name == "." else ()) for name in sorted(paths)}


def _outside_repo_state(root, prof, name):
    skip = (".factory/", prof["tracker"]["root"]) if name == "." else (".factory/",)
    return _repo_state(Path(root) / name, skip)


def repo_changes(root, name, before, after):
    changes = [f"{k} {before[k] or '(detached)'} -> {after[k] or '(detached)'}"
               for k in ("branch", "head") if before[k] != after[k]]
    if before["head"] != after["head"] and "none" not in (before["head"], after["head"]):
        changes.extend(f"gitlink {p}" for p in G.gitlinks(Path(root) / name, before["head"], after["head"], check=False))
    for path in sorted(before["files"].keys() | after["files"].keys()):
        old, new = before["files"].get(path, ""), after["files"].get(path, "")
        if old != new:
            changes.append(f"staged gitlink {path}" if old.startswith(":") or new.startswith(":") else path)
    return changes


def outside_changes(root, prof, run):
    out = []
    for name, before in run.get("outside_repos", {}).items():
        if name in run["repos"]:
            continue
        if name == ".":
            # Factory 1.1.1 included tracker files in the saved umbrella snapshot.
            before = {**before, "files": {path: digest for path, digest in before["files"].items()
                                          if not path_has_prefix(path, prof["tracker"]["root"])}}
        changes = repo_changes(root, name, before, _outside_repo_state(root, prof, name))
        if changes:
            out.append(f"repo {name}: {', '.join(changes[:5])}")
    return out


def fingerprint(root, prof, run, skip_stems):
    """Every profile repo and the factory (branch, HEAD, content of each changed or untracked file), the run's own
    ticket, and .factory except what the hook and the engine write while the phase runs. Other tickets are left
    out: the human answers and rejects tickets while the queue runs."""
    out = {f"repo {name}": snapshot for name, snapshot in repo_checkout(root, prof).items()}
    out["factory plugin"] = _repo_state(PLUGIN_ROOT) if factory_commit() else factory_identity()
    out["ticket"] = {run["ticket"]: _file_sha(Path(root) / run["ticket"])} if run.get("ticket") else {}
    out["archived evidence"] = evidence_hashes(root, archive_dirs(root))
    fd, own = factory_dir(root), f"runs/{run['id']}/"
    fac = {}
    for p in sorted(fd.rglob("*")) if fd.is_dir() else []:
        rel = str(p.relative_to(fd))
        if not p.is_file() or rel in ("hooks.log", "hooks.log.1", "beat", own + "run.json") or rel.endswith(".tmp") or \
                rel.startswith("evaluations/") or \
                (rel.startswith(own + "ui-preflight-") and rel.endswith(".log")) or \
                any(rel.startswith(f"{own}{s}@") or rel == f"{own}prompts/{s}.md" for s in skip_stems):
            continue
        fac[rel] = _file_sha(p)
    out[".factory"] = fac
    return out


def evidence_hashes(root, directories):
    return {str(p.relative_to(root)): _file_sha(p) for directory in directories
            for p in directory.rglob("*") if p.is_file() and p.suffix in (".json", ".md", ".png", ".jpg", ".jpeg", ".webp")}


def workspace_changes(root, prof, run):
    fp = run.get("fingerprint")
    if not fp:
        return []
    now_state = json.loads(json.dumps(fingerprint(root, prof, run, fp["skip"])))
    if fp.get("format") != 2:
        now_state["factory plugin"] = _repo_state(PLUGIN_ROOT)
        now_state["archived evidence"] = {str(p.relative_to(root)): _file_sha(p) for directory in archive_dirs(root)
                                          for p in directory.glob("*/*") if p.is_file() and p.suffix in (".json", ".md")}
    out = []
    for key, before in fp["state"].items():
        after = now_state.get(key)
        if after == before:
            continue
        if key.startswith("repo "):
            out.append(f"{key}: {', '.join(repo_changes(root, key[5:], before, after)[:5])}")
            continue
        if isinstance(before, dict) and "files" in before:
            what = [k for k in ("branch", "head") if before[k] != after[k]]
            before, after = before["files"], after["files"]
        else:
            what = []
        what += sorted(f for f in {*before, *after} if before.get(f) != after.get(f))
        out.append(f"{key}: {', '.join(what[:5])}")
    return out


def tampered(root, prof, run, who):
    """Finish the run when the workspace changed while read-only agents ran."""
    changes = workspace_changes(root, prof, run)
    if changes:
        run.pop("fingerprint", None)
        finish(run, "needs-human", f"The workspace changed while the {who} ran, although it is "
                                                f"read-only: " + "; ".join(changes)[:800])
    return bool(changes)


def start_gate(root, run):
    """A fresh gate per round: drop any report written before the runner starts and expect this round's token."""
    n = str(run["rounds"]["build"])
    for suffix in (".json", ".lock"):
        (runs_dir(root) / run["id"] / f"gate-{n}{suffix}").unlink(missing_ok=True)
    run.get("gate_sha", {}).pop(n, None)
    run.setdefault("gate_token", {})[n] = secrets.token_hex(16)
    return gate_action(run)


def gate_action(run):
    return {"action": "RUN", "run": run["id"], "cmd": factory_command("gate", run["id"]), "timeout_ms": 600000,
            "note": "Blocks up to 9 minutes. If it prints RUNNING, run it again."}


def finish(run, outcome, reason=""):
    run["stage"], run["outcome"], run["ended"] = outcome, outcome, now()
    event(run, "finish", outcome=outcome, reason=reason[:500])
    run["finish_reason"] = reason
    run["pending"] = {}


def finalize_ticket(root, cfg, run):
    ticket = Path(root) / run["ticket"]
    if "finish_reason" not in run or "before_claim" in run or not ticket.is_file():
        return
    statuses = cfg["status"]
    new = {"needs-info": statuses["needs_info"], "needs-human": statuses["needs_human"],
           "delivered": statuses["ready"]}[run["outcome"]]
    text = ticket.read_text()
    if T.first_word(T.header(text, "Status")) == statuses["claimed"]:
        T.set_status(root, run["ticket"], new)
    marker = f"Factory run `{run['id']}`."
    if run["finish_reason"] and marker not in text:
        T.comment(root, run["ticket"], f"{run['finish_reason']}\n\n{marker}")


# ---- ticket runs --------------------------------------------------------------------------------

def preflight(root, prof):
    """Check the repos before switching them for a ticket."""
    tracker_root = prof["tracker"]["root"]
    if pointers := G.gitlinks(root, "--cached"):
        return "repo . has staged gitlinks: " + ", ".join(pointers)
    for repo in prof["repos"]:
        path = Path(root) / repo["path"]
        dirty = dirty_paths(path, (tracker_root, ".factory") if repo["path"] == "." else ())
        if dirty:
            return f"{repo['path']} has uncommitted changes ({', '.join(dirty[:5])}); the factory works in this checkout"
        if not git_ok(path, "rev-parse", "--verify", repo["base"]):
            return f"{repo['path']}: base {repo['base']} does not exist"
        signing = signing_problem(path)
        if signing:
            return f"{repo['path']}: {signing}"
    missing = sorted({m for g in prof["gates"] if g.get("tier", "fast") == "fast"
                      for m in G.missing_requirements(g.get("requires"))})
    if missing:
        return "fast gates need: " + ", ".join(missing)
    return None


def ui_preflight(root, prof, run, phase):
    probe = prof.get("review", {}).get("ui_preflight")
    if probe is None:
        return None
    if (not isinstance(probe, dict) or not isinstance(probe.get("cmd"), str) or not probe["cmd"].strip()
            or probe.get("repo") not in {r["path"] for r in prof["repos"]} | {"."}):
        raise FactoryError("review.ui_preflight needs a command and a configured working repo.")
    command = {**probe, "id": "ui-preflight", "expect_proof": True}
    log = runs_dir(root) / run["id"] / f"ui-preflight-{phase}.log"
    before = repo_checkout(root, prof)
    evidence = G.run_gate(root, command, log, timeout=30)
    if before != repo_checkout(root, prof):
        evidence.update(ok=False, status="fail", reason="probe changed the checkout")
    proof = {k: v for k, v in evidence.items() if k not in ("log", "tail")}
    proof["heads"] = {name: repo["head"] for name, repo in before.items()}
    run.setdefault("ui_preflight", {})[phase] = proof
    if not evidence["ok"]:
        detail = evidence.get("reason") or f"exit {evidence['exit']}"
        return {"action": "STOP", "reason": f"Live UI preflight failed ({detail}). Check {log}, restore the test stack or fixture, then continue this run."}
    return None


def check_gate_inputs(root, prof):
    stale = P.drift(root, prof)
    if stale:
        verify = factory_command("verify", "--no-setup", "--gate")
        raise FactoryError(f"Gate baselines need verification (command or inputs): {', '.join(stale)}. "
                           f"Run `{verify} <id>` on the ticket's base checkout.")


def signing_problem(repo):
    """Commits would fail: ssh signing is on but no agent can sign (a literal public key needs one, unless
    gpg.ssh.program names its own signer, such as 1Password's op-ssh-sign, which needs no SSH_AUTH_SOCK)."""
    cfg = lambda k: git(repo, "config", "--get", k, check=False)
    if cfg("commit.gpgsign") != "true" or cfg("gpg.format") != "ssh":
        return None
    if cfg("user.signingkey").startswith("ssh-") and not cfg("gpg.ssh.program") and not os.environ.get("SSH_AUTH_SOCK"):
        return "commit signing uses an ssh key from the agent, but no ssh-agent is reachable (SSH_AUTH_SOCK unset)"
    return None


def research_checkout(root, prof, stack_bases):
    """Use one pinned revision per repo before the researcher reads any files."""
    heads, switches = {}, []
    for repo in prof["repos"]:
        name = repo["path"]
        path = Path(root) / name
        ref = stack_bases.get(name, {}).get("head") or repo["base"]
        head = heads[name] = git(path, "rev-parse", "--verify", f"{ref}^{{commit}}")
        current = git(path, "rev-parse", "HEAD")
        if current == head:
            continue
        if name == "." and git(path, "diff", "--name-only", current, head, "--",
                               prof["tracker"]["root"], ".factory/profile.json"):
            raise FactoryError(f"research base {ref} changes the tracker or factory profile in {name}")
        branch = git(path, "branch", "--show-current")
        restore = ("switch", branch) if branch else ("switch", "--detach", current)
        switches.append((path, head, restore))
    changed = []
    try:
        for path, head, restore in switches:
            git(path, "switch", "--detach", head)
            changed.append((path, restore))
        check_gate_inputs(root, prof)
    except FactoryError as e:
        failures = [str(path) for path, restore in reversed(changed) if not git_ok(path, *restore)]
        if failures:
            raise FactoryError(f"{e}. Could not restore checkout: {', '.join(failures)}") from e
        raise
    return heads


def new_run(root, prof, ticket, stack):
    source = (Path(root) / ticket.path).read_bytes().decode("utf-8")
    if _sha(source) != ticket.revision:
        raise FactoryError(f"The ticket changed while preparing its run: {ticket.path}.")
    cfg = tracker_cfg(prof)
    history = [r for r in all_runs(root) if r.get("ticket") == ticket.path]
    prev = [r for r in history if r.get("outcome") == "delivered"]
    feedback = T.human_comments_since_factory(root, ticket.path)
    prior_stack = prev[-1].get("stacked_on", {}) if prev else {}
    same_stack = prior_stack == stack["stacked_on"]
    if prior_stack and not same_stack and stack["stacked_on"].items() <= prior_stack.items():
        tickets, latest = ticket_history(root, cfg)
        same_stack = K.rejected_base(prev[-1], tickets, latest, cfg["status"]) is None
    reopen = prev and feedback and prev[-1].get("contract") == ticket.contract and same_stack
    if reopen:
        check_gate_inputs(root, prof)
    research_bases = {} if reopen else research_checkout(root, prof, stack["stack_bases"])
    run = ticket_run(root, prof, ticket, stack)
    rid = run["id"]
    run["research_bases"] = research_bases
    if reopen:
        last = prev[-1]
        run.update(stage="build", repos=last["repos"], branch=last["branch"], base=last["base"],
                   reopened_from=last["id"], difficulty=last.get("difficulty"),
                   stacked_on=prior_stack, stack_bases=last.get("stack_bases", {}))
        run["spawn_ids"] = {"research": 0}
        store_result(root, rid, "research", 0, result(root, last, "research") or "", "inherited", **{"from": last["id"]})
        write_feedback(root, run, "Your earlier delivery was rejected by the human. Their comments:\n\n" + "\n".join(feedback))
        for name in run["repos"]:
            git(Path(root) / name, "switch", run["branch"])
        event(run, "reopened", feedback=feedback)
    elif history and history[-1].get("outcome") == "needs-info" and history[-1].get("contract") == ticket.contract:
        brief = result_path(root, history[-1], "research")
        if brief:
            run["previous_brief"] = str(brief)
    save_claim(root, prof, run, source)
    return run


def ticket_run(root, prof, ticket, stack):
    rid = allocate_run_id(root, f"{ticket.number}-{ticket.effort[:24]}")
    identity = factory_identity()
    return {"id": rid, "type": "ticket", "ticket": ticket.path, "ticket_ref": ticket.ref, "title": ticket.title,
            "effort": ticket.effort, "contract": ticket.contract, "plan_revision": T.plan_revision(ticket, ticket.contract),
            "brief_version": 2, "stage": "research", "rounds": {"build": 0, "gate_fail": 0, "review": 0}, "pending": {},
            "repos": [], "branch": None, "base": {}, "profile_sha": P.sha(root), "factory_identity": identity,
            "factory_sha": identity["commit"] or "unknown", "ui_proof": ticket.ui_proof, "target_refs": target_refs(prof),
            "started": now(), "ended": None, "outcome": None, "events": [], **stack}


def save_claim(root, prof, run, source, *, checkout=None):
    # Store enough to recognize the claim even if the process dies just after writing the ticket.
    run["before_claim"] = _sha(source)
    run["ticket_sha"] = _sha(T.status_text(source, tracker_cfg(prof)["status"]["claimed"]))
    run["claim_checkout"] = repo_checkout(root, prof) if checkout is None else checkout
    if "." not in run["repos"]:
        run["outside_repos"] = {".": _outside_repo_state(root, prof, ".")}
    save_run(root, run)


def pending_claims(root):
    claims = []
    for p in runs_dir(root).glob("*/run.json"):
        run = _json_or_none(p)
        if run and "before_claim" in run and not run.get("ended"):
            claims.append(run["id"])
    return sorted(claims)


def complete_claim(root, prof, cfg, run):
    ticket = run["ticket"]
    path = Path(root) / ticket
    if P.sha(root) != run["profile_sha"]:
        reason = f"The factory profile changed before claiming {ticket}."
    elif T.contract_revision(root, cfg, run["effort"]) != run["contract"]:
        reason = f"The feature contract changed before claiming {ticket}."
    elif repo_checkout(root, prof) != run["claim_checkout"]:
        reason = f"The checkout changed before claiming {ticket}."
    else:
        revision = _file_sha(path)
        if revision == run["before_claim"]:
            T.set_status(root, ticket, cfg["status"]["claimed"], expected=revision)
            revision = _file_sha(path)
        if revision == run["ticket_sha"]:
            run.pop("before_claim")
            run.pop("claim_checkout")
            if changed_contract(root, prof, run):
                return {"action": "STOP", "reason": run["finish_reason"]}
            return None
        reason = f"The ticket changed before the factory could confirm its claim: {ticket}."
    finish(run, "needs-human", reason)
    return {"action": "STOP", "reason": reason}


def write_feedback(root, run, text):
    n = run["rounds"]["build"] + 1
    p = runs_dir(root) / run["id"] / f"feedback-{n}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    run["feedback"] = str(p)


def context_for(root, prof, run):
    rdir = runs_dir(root) / run["id"]
    repo_lines = "\n".join(f"- `{r['path']}` (base `{r['base']}`)" for r in prof["repos"])
    conv = prof["conventions"]

    def ctx(role, stem):
        lines = [f"- Repository root: `{root}`", f"- Ticket: `{run['ticket']}` ({run.get('ticket_ref')})",
                 "- Result: the factory stores your final message itself; never write it to a file."]
        if role == "researcher":
            lines += [f"- Repos you may plan for:\n{repo_lines}",
                      f"- Branch name must match `{conv.get('branch_regex', '.*')}` and be one kebab-case name used in every touched repo."]
            lines.append("- Factory-pinned research bases (copy the exact SHAs for REPOS into BASES): " +
                         json.dumps(run.get("research_bases", {}), sort_keys=True))
            if run.get("previous_brief"):
                lines.append(f"- Prior research: `{run['previous_brief']}`. Start with the new ticket comments. "
                             "Reuse prior evidence after checking what the answers or intervening code changes affect.")
            if run.get("stack_bases"):
                lines.extend(f"- Stacked research base in `{name}`: `{base['branch']}` at `{base['head']}`."
                             for name, base in run["stack_bases"].items())
        if run.get("contract"):
            contract = Path(root) / prof["tracker"]["root"] / run["effort"] / "contract.md"
            lines.append(f"- Feature contract: `{contract}` (revision `{run['contract']}`).")
        if role in ("builder", "reviewer", "security", "ui-tester"):
            lines += [f"- Brief: `{result_path(root, run, 'research')}`", f"- Branch: `{run['branch']}`",
                      "- Factory-pinned repos and bases (binding for this branch and all evidence):\n" +
                      "\n".join(f"  - `{n}` from `{run['base'][n]}`" for n in run["repos"])]
        if ticket_ui_proof(root, run) == "screenshots":
            lines.append("- UI evidence required by the approved ticket: distinct narrow and wide screenshots.")
        if role == "builder":
            fast = [g for g in prof["gates"] if g["repo"] in run["repos"] and g.get("tier", "fast") == "fast"]
            lines += [f"- Round: {run['rounds']['build']}",
                      f"- Commit subjects must match `{conv.get('commit_regex', '.*')}`.",
                      "- Gates the factory will run (run the fast ones yourself first, exit code not piped):\n" +
                      "\n".join(f"  - `{g['repo']}`: `{g['cmd']}`" for g in fast)]
            if run.get("feedback"):
                lines.append(f"- Feedback to address this round: `{run['feedback']}`")
        if role in ("reviewer", "security", "ui-tester"):
            gate = latest_gate(root, run)
            if gate:
                lines.append(f"- Gate evidence: `{gate}`")
            if run.get("reviewed_heads"):
                lines.append("- Tested commits:\n" + "\n".join(
                    f"  - `{n}` at `{sha}`" for n, sha in run["reviewed_heads"].items()))
            if run["rounds"]["review"] > 1 and run.get("review_base_heads"):
                lines.append("- Round " + str(run["rounds"]["review"]) + ": review only the commits since " +
                             ", ".join(f"`{n}`@`{s}`" for n, s in run["review_base_heads"].items()) +
                             f", and whether the findings in `{rdir}` review files of earlier rounds were fixed.")
        if prof.get("rules"):
            lines.append("- Project rules not written elsewhere:\n" + "\n".join(f"  - {r}" for r in prof["rules"]))
        return "\n".join(lines) + "\n"
    return ctx


def latest_gate(root, run):
    files = sorted(run_dir(root, run["id"]).glob("gate-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return files[-1] if files else None


def overdue(root, run, stem):
    """No time limit while agents work: the guard hook touches .factory/beat on every factory agent tool call."""
    started = [e["t"] for e in run["events"] if e["event"] == "spawn" and e.get("stem") == stem]
    if not started:
        return True
    last = datetime.datetime.fromisoformat(started[-1]).timestamp()
    beat = factory_dir(root) / "beat"
    if beat.exists():
        last = max(last, beat.stat().st_mtime)
    return time.time() - last > AGENT_IDLE_MIN * 60


def wait_action(run):
    return {"action": "RUN", "run": run["id"], "cmd": factory_command("wait", run["id"]), "timeout_ms": 600000,
            "note": "Agent results are pending. Blocks up to 9 minutes. If it prints RUNNING, results are still pending."}


def respawn_or_fail(root, prof, run, role, stem):
    """A started agent is awaited, never replaced: wait while factory agents keep using tools, then ask the orchestrator to record its
    result, then stop. A result that was never started (a reopened ticket) is spawned once, then a human decides."""
    if stem in run["pending"].values():
        if not overdue(root, run, stem):
            return wait_action(run)
        if not run.get(f"asked:{stem}"):
            run[f"asked:{stem}"] = True
            n = run.get("spawn_ids", {}).get(stem)
            return {"action": "RECORD", "run": run["id"], "stem": stem, "spawn": n,
                    "cmd": factory_command("record", run["id"], stem, n),
                    "note": "The hook did not capture this result. Pipe the agent's complete final message into the "
                            "command with a quoted heredoc, then call next. If the agent returned nothing, call next."}
        release = factory_command("release", run["id"], stem)
        return {"action": "STOP", "reason": f"The {role} ({stem}) of run {run['id']} has delivered no result, and no factory agent "
                f"has used a tool for {AGENT_IDLE_MIN} minutes. If it is still running, let it finish, then start /factory:run again. If it "
                f"is gone, run `{release}`, then /factory:run starts it once more."}
    key = f"respawn:{stem}"
    if not run.get(key):
        run[key] = True
        event(run, "missing-result", stem=stem)
        return spawn(root, prof, run, [(role, stem)], context_for(root, prof, run))
    finish(run, "needs-human", f"The {role} returned no usable result twice (stage {run['stage']}).")
    return None


def spawn_builder(root, prof, run):
    if problem := build_checkout_problem(root, prof, run, check_round=False):
        finish(run, "needs-human", problem)
        return None
    run["rounds"]["build"] += 1
    run["stage"] = "build"
    run["pending"] = {}
    outside = {r["path"] for r in prof["repos"]} | {"."}
    run["outside_repos"] = {name: _outside_repo_state(root, prof, name) for name in sorted(outside - set(run["repos"]))}
    run["round_heads"] = {name: git(Path(root) / name, "rev-parse", "HEAD") for name in run["repos"]}
    run["build_evidence"] = evidence_hashes(root, [*archive_dirs(root), runs_dir(root) / run["id"]])
    prompt = runs_dir(root) / run["id"] / "prompts" / f"build-{run['rounds']['build']}.md"
    run["build_evidence"].pop(str(prompt.relative_to(root)), None)
    run["build_evidence"].pop(str((prompt.parent.parent / "run.json").relative_to(root)), None)
    return spawn(root, prof, run, [("builder", f"build-{run['rounds']['build']}")], context_for(root, prof, run))


def target_refs(prof):
    return {r["path"]: r["base"] for r in prof["repos"]}


def branch_problem(root, name, branch, base, target, start=None):
    repo = Path(root) / name
    ref = f"refs/heads/{branch}"
    head = git(repo, "rev-parse", "--verify", ref, check=False)
    if not head or any(not git_ok(repo, "merge-base", "--is-ancestor", pin, head) for pin in (base, start or base)):
        return f"repo {name}: branch {branch} at {head or '(missing)'} does not descend from its pinned base {base} and round start {start or base}."
    if git(repo, "rev-list", "--merges", f"{base}..{head}"):
        return f"repo {name}: branch {branch} contains a merge beyond the pinned base {base}."
    if target:
        integrated = git(repo, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}", check=False)
        common = git(repo, "merge-base", head, integrated, check=False) if integrated else ""
        if common and not git_ok(repo, "merge-base", "--is-ancestor", common, base):
            return f"repo {name}: branch {branch} includes {common} from target {target} beyond its pinned base {base}."
    for entry in git(repo, "reflog", "show", "--format=%H%x09%gs", ref, check=False).splitlines():
        commit, _, operation = entry.partition("\t")
        if commit == (start or base):
            break
        if operation.startswith(("merge ", "pull", "rebase")):
            return f"repo {name}: branch {branch} records a merge, pull or rebase at {commit} after {start or base}."
    return None


def build_checkout_problem(root, prof, run, *, check_round=True):
    if changes := outside_changes(root, prof, run):
        return "Checkout changed outside the declared repos during the run: " + "; ".join(changes)
    targets = run.get("target_refs", target_refs(prof))
    for name, head in run.get("recovery_targets", {}).items():
        if git(Path(root) / name, "rev-parse", "--verify", "--end-of-options",
               f"{targets[name]}^{{commit}}", check=False) != head:
            return f"repo {name}: target {targets[name]} moved during recovery."
    for name in run["repos"]:
        repo = Path(root) / name
        branch = git(repo, "branch", "--show-current")
        if branch != run["branch"]:
            return f"repo {name}: branch {branch or '(detached)'}, expected {run['branch']}."
        if not run["rounds"]["build"] and name in run.get("recovery_heads", {}):
            if git(repo, "rev-parse", "HEAD") != run["recovery_heads"][name]:
                return f"repo {name}: candidate head moved before the recovery builder started."
        base = run["base"][name]
        if base != run.get("research_bases", {}).get(name, base):
            return f"repo {name}: build base {base} differs from pinned research base {run['research_bases'][name]}."
        start = run.get("round_heads", {}).get(name) if check_round else None
        if problem := branch_problem(root, name, branch, base, targets.get(name), start):
            return problem
        pointers = G.gitlinks(repo, base, "HEAD").keys() | G.gitlinks(repo, "--cached").keys()
        if pointers:
            return f"repo {name}: gitlink changed at {', '.join(sorted(pointers))}. Integration owns submodule pointers."
    return None


def build_evidence_problem(root, run):
    for path, digest in run.get("build_evidence", {}).items():
        if _file_sha(Path(root) / path) != digest:
            return f"Run evidence changed at {path}."
    return None


def ticket_ui_proof(root, run):
    if "ui_proof" in run:
        return run["ui_proof"]
    return T.header((Path(root) / run["ticket"]).read_text(), "UI-Proof")


def ui_paths_changed(root, prof, run):
    globs = prof.get("review", {}).get("ui_paths", [])
    return bool(globs and any(G.fnmatch.fnmatch(f"{name}/{path}" if name != "." else path, pat)
                              for name in run["repos"] for path in G.changed_files(root, run, name) for pat in globs))


def declared_ui(root, run):
    return (run.get("recovery_ui") or ticket_ui_proof(root, run) == "screenshots" or
            line_field(result(root, run, "research"), "UI").lower() == "yes")


def round_files(root, run):
    """Files the current build round committed, prefixed with their repo."""
    return [f"{name}/{f}" if name != "." else f for name, start in run.get("round_heads", {}).items()
            for f in git(Path(root) / name, "diff", "--name-only", f"{start}..refs/heads/{run['branch']}").splitlines()]


def ui_handoff(root, prof, run):
    path = (prof.get("review") or {}).get("ui_skill_file")
    if not isinstance(path, str) or not path:
        return None
    if not declared_ui(root, run) and run.get("ui_skill_round") != run["rounds"]["build"]:
        globs = prof["review"].get("ui_paths", [])
        if not globs or run["rounds"]["build"] == 1 or not any(
                G.fnmatch.fnmatch(f"{repo}/{path}" if repo != "." else path, pattern)
                for repo in run["repos"] for path in G.changed_files(root, run, repo) for pattern in globs):
            return None
    try:
        skill = Path(path).expanduser().read_text()
    except (OSError, LookupError, ValueError):
        return None
    header = skill.split("---", 2)
    return skill if len(header) == 3 and not header[0] and line_field(header[1], "name") == UI_SKILL else None


def loaded_skills(root, run, stem):
    """Skills the agent of this spawn loaded, read from its transcript; None when its result has no transcript."""
    proof = _json_or_none(runs_dir(root) / run["id"] / f"{stem}@{run['spawn_ids'][stem]}.prov.json") or {}
    try:
        lines = Path(proof["transcript"]).read_text().splitlines()
    except (KeyError, TypeError, OSError):
        return None
    out = set()
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant":
            continue
        for block in (entry.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill":
                out.add(str((block.get("input") or {}).get("skill", "")).split(":")[-1])
    return out


def ui_skill_problem(root, prof, run, stem):
    """Why this build round broke the UI rule (load UI_SKILL whenever the round changes UI files), or None."""
    pats = prof.get("review", {}).get("ui_paths", [])
    ui = [f for f in round_files(root, run) if any(G.fnmatch.fnmatch(f, p) for p in pats)]
    round_no = run["rounds"]["build"]
    adopted_ui = run.get("recovery_ui") and round_no == 1
    if not ui and run.get("ui_skill_round") != round_no and not adopted_ui:
        return None
    prompt = runs_dir(root) / run["id"] / "prompts" / f"{stem}.md"
    proof = run.get("ui_prompt_proof", {}).get(stem)
    if (proof and proof == {"spawn": run["spawn_ids"][stem], "digest": _file_sha(prompt)}
            and prompt.is_file() and line_field(result(root, run, stem), "UI-Skill-SHA256") == proof["digest"]):
        return None
    skills = loaded_skills(root, run, stem)
    if skills is None:
        return f"Whether the builder loaded the `{UI_SKILL}` skill cannot be verified: its result has no transcript."
    if UI_SKILL in skills:
        return None
    where = ", ".join(ui[:5]) or ("in the adopted candidate" if adopted_ui else "in the round before")
    return f"The builder did not load the `{UI_SKILL}` skill for UI files ({where})."


def spawn_reviewers(root, prof, run, checkout):
    run["rounds"]["review"] += 1
    n = run["rounds"]["review"]
    files = [f for name in run["repos"] for f in (f"{name}/{p}" if name != "." else p
                                                  for p in G.changed_files(root, run, name, checkout[name]["head"]))]
    review = prof.get("review", {})
    roles = [("reviewer", f"review-{n}")]
    if any(G.fnmatch.fnmatch(f, pat) for f in files for pat in review.get("security_paths", [])):
        roles.append(("security", f"security-{n}"))
    if declared_ui(root, run) or ui_paths_changed(root, prof, run):
        roles.append(("ui-tester", f"ui-{n}"))      # every round: a backend-only fix can still break the screen
    run["stage"], run["review_stems"] = "review", [s for _, s in roles]
    run["review_base_heads"] = run.get("reviewed_heads", {})
    run["reviewed_heads"] = {name: checkout[name]["head"] for name in run["repos"]}
    return spawn(root, prof, run, roles, context_for(root, prof, run))


def advance(root, prof, run):
    """Return the next action for this run, or None when it reached an end state."""
    stage = run["stage"]
    if run.get("paused"):
        resume = factory_command("resume", run["id"])
        return {"action": "STOP", "reason": f"Run {run['id']} is paused. Use `{resume}` and continue with /factory:run."}
    if stage == "build":
        stem = f"build-{run['rounds']['build']}"
        text = result(root, run, stem)
        if text is None and stem in run["pending"].values():
            return respawn_or_fail(root, prof, run, "builder", stem)
    if run.get("factory_identity") and run["factory_identity"] != factory_identity():
        return {"action": "STOP", "reason": "The loaded Factory runtime differs from this run's recorded identity. Restore it to continue."}
    if P.sha(root) != run["profile_sha"]:
        finish(run, "needs-human", "The factory profile changed since this run started. Check the gates before reopening.")
        return None
    if stage == "research":
        text = result(root, run, "research")
        if text is None:
            if not any(e["event"] == "spawn" for e in run["events"]):
                if changed_contract(root, prof, run):
                    return None
                if changes := outside_changes(root, prof, run):
                    finish(run, "needs-human", "Checkout changed during research preflight: " + "; ".join(changes))
                    return None
                for name, sha in run.get("research_bases", {}).items():
                    if git(Path(root) / name, "rev-parse", "HEAD") != sha:
                        finish(run, "needs-human", f"repo {name}: research checkout changed from pinned commit {sha}.")
                        return None
                if ticket_ui_proof(root, run) == "screenshots":
                    if action := ui_preflight(root, prof, run, "before-research"):
                        return action
                return spawn(root, prof, run, [("researcher", "research")], context_for(root, prof, run))
            return respawn_or_fail(root, prof, run, "researcher", "research")
        if tampered(root, prof, run, "researcher"):
            return None
        if changed_contract(root, prof, run):
            return None
        v = verdict(text)
        if v == "NEEDS-INFO":
            finish(run, "needs-info", "Questions before this can be built:\n" + section(text, "Questions"))
            return None
        if v != "READY":
            finish(run, "needs-human", f"Research ended with verdict {v}.")
            return None
        return start_build(root, prof, run, text)
    if stage == "build":
        if changed_contract(root, prof, run):
            return None
        if problem := build_checkout_problem(root, prof, run):
            finish(run, "needs-human", problem)
            return None
        if problem := build_evidence_problem(root, run):
            finish(run, "needs-human", problem)
            return None
        if not run["rounds"]["build"]:
            if declared_ui(root, run):
                if action := ui_preflight(root, prof, run, "before-build"):
                    return action
            return spawn_builder(root, prof, run)
        if text is None:
            return respawn_or_fail(root, prof, run, "builder", stem)
        v = verdict(text)
        if v == "DONE":
            if declared_ui(root, run) or ui_paths_changed(root, prof, run):
                if action := ui_preflight(root, prof, run, f"before-gate-{run['rounds']['build']}"):
                    return action
            problem = ui_skill_problem(root, prof, run, stem)
            if problem:
                if run.get("ui_skill_round") == run["rounds"]["build"]:
                    finish(run, "needs-human", problem + " A reminder round did not change that.")
                    return None
                run["ui_skill_round"] = run["rounds"]["build"] + 1
                event(run, "ui-skill-missing", stem=stem)
                write_feedback(root, run, problem + f"\n\nFollow the attached `{UI_SKILL}` skill, or load it with "
                               "the Skill tool if it is not attached. Check your UI change against it, "
                               "fix what it finds, commit, and report again.")
                return spawn_builder(root, prof, run)
            path = result_path(root, run, stem)
            if path is None or path.read_text() != text:
                finish(run, "needs-human", f"Builder evidence for {stem} changed before the gate.")
                return None
            for file in (path, path.with_suffix(".prov.json")):
                run.setdefault("build_evidence", {})[str(file.relative_to(root))] = _file_sha(file)
            run["stage"] = "gate"
            run["pending"] = {}
            return start_gate(root, run)
        finish(run, "needs-human",
               f"Builder reported {v}: " + (section(text, "Blocked") or text.splitlines()[0])[:800])
        return None
    if stage == "gate":
        if changed_contract(root, prof, run):
            return None
        if problem := build_evidence_problem(root, run):
            finish(run, "needs-human", problem)
            return None
        n = str(run["rounds"]["build"])
        token = run.get("gate_token", {}).get(n)
        gfile = runs_dir(root) / run["id"] / f"gate-{n}.json"
        g = _json_or_none(gfile)
        if token and isinstance(g, dict) and g.get("token") == token:
            digest = _file_sha(gfile)
            if run.setdefault("gate_sha", {}).setdefault(n, digest) != digest:
                finish(run, "needs-human", f"Gate evidence changed at {gfile}.")
                return None
        if problem := build_checkout_problem(root, prof, run):
            finish(run, "needs-human", problem)
            return None
        if not token:
            return start_gate(root, run)
        if not isinstance(g, dict) or g.get("token") != token:
            return gate_action(run)
        if g.get("checkout_changed"):
            finish(run, "needs-human", "The checkout changed while the gates ran in " +
                   ", ".join(g["checkout_changed"]) + ". Review the checkout before reopening.")
            return None
        checkout = repo_checkout(root, prof)
        if g.get("checkout") != checkout:
            if any(s["files"] or s["head"] == "none" or (name in run["repos"] and s["branch"] != run["branch"])
                   for name, s in checkout.items()):
                finish(run, "needs-human", "The checkout changed after the gates ran. Review the workspace before reopening.")
                return None
            event(run, "gate-refresh", reason="Checkout differs from the gate report or the report has no checkout.")
            return start_gate(root, run)
        skipped = [r for r in g["results"] if r["status"] == "skipped"]
        if skipped:
            finish(run, "needs-human", "Gates not run on this machine, so the change is not verified: " +
                   "; ".join(f"`{r['id']}` ({r.get('reason')})" for r in skipped))
            return None
        if g["ok"]:
            probe = run.get("ui_preflight", {}).get(f"before-gate-{n}", {})
            heads = {name: repo["head"] for name, repo in checkout.items()}
            if (declared_ui(root, run) or ui_paths_changed(root, prof, run)) and probe.get("heads") != heads:
                if action := ui_preflight(root, prof, run, f"before-review-{n}"):
                    return action
            return spawn_reviewers(root, prof, run, checkout)
        run["rounds"]["gate_fail"] += 1
        if run["rounds"]["gate_fail"] > MAX_GATE_FAILS:
            finish(run, "needs-human", "Gates still red after the builder's fix rounds:\n" + gate_digest(g))
            return None
        write_feedback(root, run, "The factory gate failed. Fix the causes, not the checks.\n\n" + gate_digest(g, tails=True))
        return spawn_builder(root, prof, run)
    if stage == "review":
        texts = {s: result(root, run, s) for s in run["review_stems"]}
        missing = [s for s, t in texts.items() if t is None]
        if missing:
            return respawn_or_fail(root, prof, run, REVIEW_ROLES[missing[0].split("-")[0]], missing[0])
        if (declared_ui(root, run) or ui_paths_changed(root, prof, run)) and not any(
                stem.startswith("ui-") for stem in run["review_stems"]):
            # An older run can already be in review without its required tester.
            if tampered(root, prof, run, "reviewers") or changed_contract(root, prof, run):
                return None
            if action := ui_preflight(root, prof, run, "before-review"):
                return action
            stem = f"ui-{run['rounds']['review']}"
            run["review_stems"].append(stem)
            run["pending"] = {}
            return spawn(root, prof, run, [("ui-tester", stem)], context_for(root, prof, run))
        if tampered(root, prof, run, "reviewers"):
            return None
        if changed_contract(root, prof, run):
            return None
        invalid = [s for s, t in texts.items() if verdict(t) not in VALID_VERDICTS[REVIEW_ROLES[s.split("-")[0]]]]
        if invalid:
            finish(run, "needs-human", f"{', '.join(invalid)} returned no valid VERDICT line, so the "
                                                    f"review cannot count as passed.")
            return None
        blocked = [s for s, t in texts.items() if s.startswith("ui-") and verdict(t) == "BLOCKED"]
        if blocked:
            finish(run, "needs-human", "UI change not checked live: " +
                   (section(texts[blocked[0]], "Blocked") or "the ui-tester could not render it")[:800])
            return None
        must_fix = []
        for stem, text in texts.items():
            for m in FINDING.finditer(text):
                if m.group(1).lower() in ("blocker", "required"):
                    must_fix.append(stem)
                    break
            if verdict(text) == "CHANGES" and stem not in must_fix:
                must_fix.append(stem)
        if not must_fix:
            for stem, text in texts.items():
                if not stem.startswith("ui-"):
                    continue
                check = section(text, "Browser check")
                visual = ticket_ui_proof(root, run) == "screenshots"
                fields = ["Browser", "Screen", "Observation"] + (["Narrow", "Wide"] if visual else [])
                if not all(re.search(rf"(?im)^{field}:[ \t]*\S", check) for field in fields):
                    finish(run, "needs-human", "UI review supplied no browser check.")
                    return None
                local = runs_dir(root) / run["id"]
                images = archive_screenshots(local, stem, text)
                captions = re.findall(r"(?m)^-\s+`?(/tmp/factory-ui-[\w-]+/[\w.-]+\.(?:png|jpe?g|webp))`?\s*:\s*(.+)$",
                                      section(text, "Screenshots"))
                views = {view: {path for path, caption in captions if path in images and
                                re.search(rf"\b{view}\b", caption, re.I)} for view in ("narrow", "wide")}
                if visual and not any(_file_sha(local / images[n]) != _file_sha(local / images[w])
                                      for n in views["narrow"] for w in views["wide"]):
                    finish(run, "needs-human", "UI review supplied no required screenshots.")
                    return None
                run.setdefault("ui_captures", {})[stem] = images
                run.setdefault("ui_image_sha", {}).update({rel: _file_sha(local / rel) for rel in images.values()})
            return deliver(root, prof, run, texts)
        if run["rounds"]["review"] >= MAX_REVIEW_ROUNDS:
            finish(run, "needs-human", f"Review still asks for changes after {MAX_REVIEW_ROUNDS} rounds; see run {run['id']}.")
            return None
        write_feedback(root, run, "Reviewers asked for changes. Fix every blocker and required finding; nits are optional.\n\n" +
                       "\n\n".join(f"## {s}\n{texts[s]}" for s in must_fix))
        return spawn_builder(root, prof, run)
    return None


def changed_contract(root, prof, run):
    effort = run.get("effort") or run["ticket_ref"].rsplit("/", 1)[0]
    cfg = tracker_cfg(prof)
    revision = T.contract_revision(root, cfg, effort)
    if revision != run.get("contract") or (revision is not None and
            effort in T.contract_issues(root, cfg, T.load(root, cfg))):
        reason = "The feature contract or its ticket revisions changed during this run. Reconcile the effort's tickets."
    elif run.get("ticket_sha") and run["ticket_sha"] != _file_sha(Path(root) / run["ticket"]):
        reason = "The ticket changed during this run."
    elif run.get("stacked_on"):
        tickets, latest = ticket_history(root, cfg)
        path = K.rejected_base(run, tickets, latest, cfg["status"])
        for name, base in run.get("stack_bases", {}).items():
            ticket = tickets.get(base["ticket"])
            if ticket and ticket.status == cfg["status"]["ready"] and git(
                    Path(root) / name, "rev-parse", "--verify", f"refs/heads/{base['branch']}",
                    check=False) != base["head"]:
                path = base["ticket"]
                break
        if not path:
            return False
        reason = f"Stacked base changed or was rejected: {path}."
    else:
        return False
    finish(run, "needs-human", reason + " Reopen this ticket to start a new run.")
    return True


def start_build(root, prof, run, brief):
    names = {r["path"]: r for r in prof["repos"]}
    branch = line_field(brief, "BRANCH")
    repos = [x.strip().strip("`") for x in line_field(brief, "REPOS").split(",") if x.strip()]
    rx = prof["conventions"].get("branch_regex")
    problems = []
    if not branch or (rx and not re.match(rx, branch)) or not git_ok(root, "check-ref-format", "--branch", branch):
        problems.append(f"BRANCH '{branch}' does not match {rx}")
    unknown = [r for r in repos if r not in names]
    if not repos or unknown or len(set(repos)) != len(repos):
        problems.append(f"REPOS must list repos from the profile; unknown: {unknown or 'none given'}")
    bases = {name: (run.get("research_bases", {}).get(name) or run.get("stack_bases", {}).get(name, {}).get("head")
                    or git(Path(root) / name, "rev-parse", "--verify", f"{names[name]['base']}^{{commit}}"))
             for name in repos if name in names}
    requested = T.header(brief, "BASES")
    if requested is not None or run.get("brief_version") == 2:
        try:
            requested = json.loads(requested or "null")
        except ValueError:
            requested = None
        if requested != bases:
            problems.append("BASES must equal the Factory-pinned SHAs for REPOS: " + json.dumps(bases, sort_keys=True))
    prior = [r for r in all_runs(root) if r.get("ticket") == run["ticket"] and r["id"] != run["id"]]
    targets = run.get("target_refs", target_refs(prof))
    for name in [] if problems else repos:
        repo = Path(root) / name
        if git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            owners = [r for r in prior if r.get("branch") == branch and name in r.get("repos", [])]
            if not owners:
                problems.append(f"branch {branch} already exists in {name} and belongs to no earlier run of this ticket")
            elif owners[-1].get("stacked_on", {}) != run.get("stacked_on", {}):
                problems.append(f"branch {branch} in {name} was built on different dependencies; choose a new branch")
            elif owners[-1].get("base", {}).get(name) != bases[name]:
                problems.append(f"branch {branch} in {name} was built on a different pinned base; choose a new branch")
            elif problem := branch_problem(root, name, branch, bases[name], targets.get(name)):
                problems.append(problem)
    if problems:
        if not run.get("brief_retry"):
            run["brief_retry"] = True
            run["pending"] = {}
            return spawn(root, prof, run, [("researcher", "research")], context_for(root, prof, run),
                         extra="\n# Your first brief was refused\n" + "\n".join(f"- {p}" for p in problems) + "\n")
        finish(run, "needs-human", "Research brief unusable: " + "; ".join(problems))
        return None
    if declared_ui(root, run):
        if action := ui_preflight(root, prof, run, "before-build"):
            return action
    if changed_contract(root, prof, run):
        return None
    for name in repos:
        path = Path(root) / name
        if git_ok(path, "rev-parse", "--verify", f"refs/heads/{branch}"):
            git(path, "switch", branch)
        else:
            git(path, "switch", "-c", branch, bases[name])
    run.update(repos=repos, branch=branch, base=bases)
    event(run, "branches", branch=branch, repos=repos)
    given = (re.findall(r"[a-z]+", line_field(brief, "DIFFICULTY").lower()) or [""])[0]
    run["difficulty"] = given if given in DIFFICULTY_MODELS else "medium"
    event(run, "difficulty", level=run["difficulty"], given=given)
    return spawn_builder(root, prof, run)


def gate_digest(g, tails=False):
    out = [f"- convention: {p}" for p in g.get("problems", [])]
    for r in g.get("results", []):
        if r["status"] == "fail":
            out.append(f"- gate `{r['id']}` failed (`{r['cmd']}` in `{r['repo']}`, exit {r.get('exit')}, counts {r.get('counts')})")
            if r.get("reason"):
                out[-1] += " " + r["reason"]
            if tails:
                out.append("```\n" + r.get("tail", "") + "\n```")
    return "\n".join(out) or "- no detail"


def deliver(root, prof, run, review_texts):
    n = str(run["rounds"]["build"])
    gfile = latest_gate(root, run)
    if not gfile or _file_sha(gfile) != run.get("gate_sha", {}).get(n):
        finish(run, "needs-human", "The gate report changed after the gate ran; the delivery is not trusted.")
        return None
    g = read_json(gfile) or {}
    if g.get("checkout") != repo_checkout(root, prof) or P.sha(root) != run["profile_sha"]:
        finish(run, "needs-human", "The checkout or profile no longer matches the gate evidence. Run the gates again before delivery.")
        return None
    if problem := build_checkout_problem(root, prof, run):
        finish(run, "needs-human", problem)
        return None
    build = result(root, run, f"build-{run['rounds']['build']}") or ""
    brief = result(root, run, "research") or ""
    verified = []
    for r in g.get("results", []):
        if r["status"] == "skipped":
            verified.append(f"- `{r['cmd']}` ({r['repo']}): not run, {r['reason']}")
        else:
            c = r.get("counts")
            verified.append(f"- `{r['cmd']}` ({r['repo']}): exit {r['exit']}" + (f", {c['passed']} passed, {c['failed']} failed" if c else ""))
    for stem, text in review_texts.items():
        verified.append(f"- {stem}: {verdict(text)}")
    nits = [m.group(0).strip() for t in review_texts.values() for m in re.finditer(r"^\s*-\s*\[nit\].*$", t, re.M | re.I)]
    ctype = line_field(brief, "COMMIT_TYPE") or "FEAT"
    stacked = "\n".join(f"- `{name}` is stacked on `{base['branch']}` at `{base['head']}`."
                        for name, base in run.get("stack_bases", {}).items() if name in run["repos"])
    targets = run.get("target_refs", target_refs(prof))
    integration = "\n".join(f"- `{name}` at `{head}` → `{targets[name]}`."
                            for name, head in run["reviewed_heads"].items() if head != run["base"][name])
    pr = (f"{ctype}: {run['title']}\n\n## Problem\n{section(brief, 'Problem')}\n\n## Change\n{section(build, 'Change')}\n\n"
          + (f"## Merge order\n{stacked}\n\n" if stacked else "")
          + f"## Integration targets\n{integration}\n\n"
          + "## Verified\n" + "\n".join(verified) + "\n" + (("\nOpen nits:\n" + "\n".join(nits) + "\n") if nits else ""))
    (runs_dir(root) / run["id"] / "pr.md").write_text(pr)
    pr_path = (archive_path(root, prof, run) / "pr.md").relative_to(root)
    finish(run, "delivered", f"Built on branch `{run['branch']}` in {', '.join(run['repos'])}. "
                                         f"After merging the reviewed commits into their repo targets, run `factory confirm-merge {run['ticket_ref']}`. "
                                         f"To request changes, set Status back to open and leave a comment. "
                                         f"PR text: `{pr_path}`")
    return None


# ---- learn runs ---------------------------------------------------------------------------------

def start_learn(root, prof, key, evidence):
    rid = allocate_run_id(root, "learn")
    run = {"id": rid, "type": "learn", "stage": "learn", "signal": key, "evidence_runs": evidence["runs"],
           "factory_head": git(PLUGIN_ROOT, "rev-parse", "HEAD"),
           "factory_branch": git(PLUGIN_ROOT, "branch", "--show-current"), "proposal_only": True,
           "factory_identity": factory_identity(),
           "pending": {}, "rounds": {"build": 0, "review": 0},
           "started": now(), "ended": None, "outcome": None, "events": []}

    run["learn_context"] = (f"- Factory repository: {PLUGIN_ROOT} at {run['factory_head']}\n"
                            f"- Signal: {key} ({len(evidence['runs'])} runs)\n\n## Evidence\n\n{evidence['digest']}\n")
    action = spawn(root, prof, run, [("learner", "learn")], lambda _role, _stem: run["learn_context"])
    save_run(root, run)
    set_active(root, rid)
    return action


def builder_tree_digest(path):
    if not Path(path).is_dir() or Path(path).is_symlink():
        raise FactoryError("Builder replay checkout is missing.")
    digest = hashlib.sha256()
    for file in sorted(Path(path).rglob("*")):
        if ".git" in file.relative_to(path).parts or "__pycache__" in file.parts:
            continue
        if file.is_symlink():
            raise FactoryError("Replay checkout contains a symlink.")
        if file.is_file():
            digest.update(str(file.relative_to(path)).encode() + b"\0" + file.read_bytes() + b"\0")
    return digest.hexdigest()


def builder_replay(root, prof, run, candidate, recipe):
    evidence = runs_dir(root) / run["id"] / "builder-replay"
    base = run["factory_head"]
    if "builder_replay" not in run:
        evidence.mkdir(parents=True, exist_ok=True)
        files = git(PLUGIN_ROOT, "ls-tree", "-r", "--name-only", base, "--", recipe["fixture"]).splitlines()
        if not files or any(not f.startswith(recipe["fixture"] + "/") for f in files):
            raise FactoryError("Builder replay fixture is missing.")
        check = git(PLUGIN_ROOT, "show", f"{base}:{recipe['checks']}", strip=False)
        (evidence / "checks.py").write_text(check)
        (evidence / "recipe.json").write_text(json.dumps(recipe, indent=2) + "\n")
        for stem in ("replay-baseline", "replay-candidate"):
            checkout = evidence / stem
            checkout.mkdir()
            for file in files:
                entry = git(PLUGIN_ROOT, "ls-tree", base, "--", file)
                if not entry.startswith("100644 blob "):
                    raise FactoryError("Replay fixture must contain regular files.")
                target = checkout / file[len(recipe["fixture"]) + 1:]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(git(PLUGIN_ROOT, "show", f"{base}:{file}", strip=False))
            git(checkout, "init", "-q")
            git(checkout, "add", ".")
            git(checkout, "-c", "user.name=Factory", "-c", "user.email=factory@example.com", "-c", "commit.gpgsign=false",
                "commit", "-qm", "CHORE: replay fixture")
        run["builder_replay"] = {"inputs": builder_tree_digest(evidence / "replay-baseline"),
                                 "checks": hashlib.sha256(check.encode()).hexdigest(), "base": base}
    state = run["builder_replay"]
    if ((evidence / "recipe.json").read_text() != json.dumps(recipe, indent=2) + "\n" or
            hashlib.sha256((evidence / "checks.py").read_bytes()).hexdigest() != state["checks"]):
        raise FactoryError("Builder replay inputs changed.")
    baseline = evidence / "replay-baseline"
    if "baseline_digest" in state and builder_tree_digest(baseline) != state["baseline_digest"]:
        raise FactoryError("Builder replay baseline checkout changed after scoring.")
    for stem, instructions in (("replay-baseline", candidate["before"]), ("replay-candidate", candidate["after"])):
        checkout = evidence / stem
        if stem not in state:
            answer = result(root, run, stem)
            if answer is None:
                if stem not in run.get("spawn_ids", {}) and builder_tree_digest(checkout) != state["inputs"]:
                    raise FactoryError("Builder replay starting checkout changed.")
                run["stage"] = stem
                prompt = (f"Work only in {checkout}. This is a disposable Git checkout. "
                          f"Starting code is committed. Task: {recipe['task']}\n"
                          "This replay has no ticket, brief, branch requirement, or prescribed gates; "
                          "ignore those normal run instructions. Commit or leave your patch in this checkout. "
                          "Return your normal builder verdict when finished. The owner runs acceptance checks independently.")
                return await_learning_agent(root, prof, run, "builder", stem, lambda _role, _stem: prompt, instructions)
            builder_tree_digest(checkout)
            try:
                check = subprocess.run([sys.executable, str(evidence / "checks.py"), str(checkout)],
                                       capture_output=True, text=True, timeout=30)
                scores = json.loads(check.stdout)
            except (ValueError, OSError, subprocess.TimeoutExpired) as e:
                raise FactoryError(f"{stem} acceptance checks did not produce scores.") from e
            if check.returncode or not isinstance(scores, dict) or not scores or any(type(v) is not bool for v in scores.values()):
                raise FactoryError(f"{stem} acceptance checks failed to run.")
            state[stem] = scores
            state[stem + "_digest"] = builder_tree_digest(checkout)
            write_json(evidence / (stem + "-checks.json"), {"scores": scores, "stdout": check.stdout, "stderr": check.stderr})
            if stem == "replay-baseline":
                state["baseline_digest"] = state[stem + "_digest"]
                if all(scores.values()):
                    raise FactoryError("Baseline already passes every replay check.")
    if (S.checkout_changed(run) or (evidence / "recipe.json").read_text() != json.dumps(recipe, indent=2) + "\n" or
            hashlib.sha256((evidence / "checks.py").read_bytes()).hexdigest() != state["checks"]):
        raise FactoryError("Builder replay inputs changed during scoring.")
    old, new = state["replay-baseline"], state["replay-candidate"]
    if old.keys() != new.keys() or any(old[k] and not new[k] for k in old) or not any(not old[k] and new[k] for k in old):
        raise FactoryError("Builder replay did not improve while preserving passing checks.")
    if builder_tree_digest(baseline) != state["baseline_digest"] or builder_tree_digest(evidence / "replay-candidate") != state["replay-candidate_digest"]:
        raise FactoryError("Builder replay checkout changed after scoring.")
    return None


def advance_learn(root, prof, run):
    if not run.get("proposal_only") or S.checkout_changed(run):
        reason = f"The factory checkout {PLUGIN_ROOT} changed outside learner run {run['id']}. Review it before restarting learning."
        if not run.get("proposal_only"):
            reason = "This learner run predates isolated proposals. Review the checkout before restarting learning."
        finish(run, "interrupted", reason)
        return {"action": "STOP", "reason": reason}
    text = result(root, run, "learn")
    if run["stage"] == "learn" and text is None:
        return await_learning_agent(root, prof, run, "learner", "learn",
                                    lambda _role, _stem: run["learn_context"])
    key, evidence = run["signal"], run["evidence_runs"]
    if verdict(text) == "NO-CHANGE":
        S.mark_covered(root, key, evidence, None, "NO-CHANGE")
        finish(run, "no-change", section(text, "Human"))
        return None
    try:
        if verdict(text) != "CHANGED":
            raise FactoryError("Learner must return CHANGED or NO-CHANGE.")
        proposal = section(text, "Candidate")
        fence = re.fullmatch(r"```json\n(.*)\n```", proposal, re.S)
        candidate = S.prepare_candidate(run["factory_head"], fence[1] if fence else proposal)
        cases = S.replay_cases(run["factory_head"], key, candidate["path"])
        if not cases:
            reason = f"Proposal in {result_path(root, run, 'learn')} awaits independent replay cases."
            S.mark_tried(root, key, evidence, [reason], "proposed")
            finish(run, "proposed", reason)
            return None
        if candidate["path"] == "roles/builder.md":
            try:
                action = builder_replay(root, prof, run, candidate, cases)
            except OSError as e:
                raise FactoryError("Builder replay inputs are missing or unreadable.") from e
            if action is not None:
                return action
            commit = S.adopt_candidate(run, candidate)
            S.mark_covered(root, key, evidence, commit, "CHANGED")
            finish(run, "changed", f"Adopted {candidate['path']} at {commit}.")
            return None
        role = "researcher" if candidate["path"] == "roles/researcher.md" else "reviewer"
        outcomes = ("READY", "NEEDS-INFO") if role == "researcher" else ("PASS", "CHANGES")
        task = "Plan" if role == "researcher" else "Review"
        prompt = (f"\n{task} each case separately using the instructions above. Use only the supplied case text. "
                  "Return VERDICT: REPLAYED and a '## Results' section containing a JSON object that maps "
                  f"each case ID to {outcomes[0]} or {outcomes[1]}.\n\n" +
                  json.dumps({label: case["prompt"] for label, case in cases.items()}, indent=2))
        expected = {label: case["expected"] for label, case in cases.items()}
        for stem, instructions in (("replay-baseline", candidate["before"]), ("replay-candidate", candidate["after"])):
            answer = result(root, run, stem)
            if answer is None:
                run["stage"] = stem
                return await_learning_agent(root, prof, run, role, stem, lambda _role, _stem: prompt, instructions)
            report = section(answer, "Results")
            fences = re.findall(r"^```json[ \t]*\n(.*?)\n```[ \t]*$", report, re.M | re.S)
            if len(re.findall(r"^```json", report, re.M)) > 1 or len(fences) > 1:
                raise FactoryError(f"{stem} returned more than one JSON block.")
            scores = json.loads(fences[0] if fences else report)
            if (verdict(answer) != "REPLAYED" or not isinstance(scores, dict) or scores.keys() != expected.keys() or
                    any(value not in outcomes for value in scores.values())):
                raise FactoryError(f"{stem} did not return a verdict for every replay case.")
            if stem == "replay-baseline" and scores == expected:
                raise FactoryError("Baseline already passes every replay case.")
            if stem == "replay-candidate" and scores != expected:
                raise FactoryError("Candidate did not pass every replay case.")
        commit = S.adopt_candidate(run, candidate)
    except (FactoryError, ValueError) as e:
        S.mark_tried(root, key, evidence, [str(e)])
        finish(run, "rejected", str(e))
        return None
    S.mark_covered(root, key, evidence, commit, "CHANGED")
    finish(run, "changed", f"Adopted {candidate['path']} at {commit}.")
    return None


def await_learning_agent(root, prof, run, role, stem, context, instructions=None):
    if stem in run["pending"].values():
        return respawn_or_fail(root, prof, run, role, stem)
    if run.get(f"respawn:{stem}"):
        reason = f"{stem} returned no result twice."
        S.mark_tried(root, run["signal"], run["evidence_runs"], [reason])
        finish(run, "rejected", reason)
        return None
    if stem in run.get("spawn_ids", {}):
        run[f"respawn:{stem}"] = True
    run["pending"] = {}
    return spawn(root, prof, run, [(role, stem)], context, instructions=instructions)


# ---- entry points -------------------------------------------------------------------------------

def all_runs(root):
    out = []
    paths = {f.parent.name: f for directory in archive_dirs(root) for f in directory.glob("*/run.json")}
    paths.update({f.parent.name: f for f in runs_dir(root).glob("*/run.json")})
    for _, f in sorted(paths.items()):
        r = read_json(f)
        if r:
            out.append(r)
    return out


def ticket_history(root, cfg):
    tickets = {t.path: t for t in T.load(root, cfg)}
    latest = {r["ticket"]: r for r in all_runs(root) if r.get("ticket") in tickets}
    return tickets, latest


def feature_evidence(root, effort):
    """Describe which ticket deliveries are covered by the current implementation checkout."""
    prof = P.load(root)
    cfg = tracker_cfg(prof)
    tickets, latest = ticket_history(root, cfg)
    feature = [t for t in tickets.values() if t.effort == effort and t.type in cfg["build_types"]]
    if not feature:
        raise FactoryError(f"No build tickets for effort {effort!r}.")
    revision = T.contract_revision(root, cfg, effort)
    code = {}
    ignored = (".factory/", cfg["root"].rstrip("/") + "/")
    for repo in prof["repos"]:
        name = repo["path"]
        path = Path(root) / name
        initialized = git(path, "rev-parse", "--show-toplevel", check=False) == str(path.resolve())
        code[name] = {"head": git(path, "rev-parse", "HEAD", check=False) if initialized else None,
                      "dirty": bool(dirty_paths(path, ignored if name == "." else ())) if initialized else None}
    deliveries = []
    for ticket in feature:
        row = {"ticket": ticket.ref, "path": ticket.path, "status": ticket.status,
               "ticket_revision": _file_sha(Path(root) / ticket.path)}
        deliveries.append(row)
        if ticket.status in {"wontfix", "superseded", "declined"}:
            row["delivery"] = "discarded"
            continue
        if ticket.status not in {*cfg["status"]["done"], cfg["status"]["ready"]}:
            row["delivery"] = "unfinished"
            continue
        run = latest.get(ticket.path, {})
        heads = run.get("reviewed_heads", {})
        if run.get("outcome") != "delivered" or not heads:
            row["delivery"] = "no recorded review"
            continue
        row["run"] = str(run_dir(root, run["id"]).relative_to(root))
        row["reviewed_heads"] = heads
        if run.get("contract") != revision:
            row["delivery"] = "previous contract"
        elif K.rejected_base(run, tickets, latest, cfg["status"]):
            row["delivery"] = "base delivery superseded"
        elif any(name not in code or not code[name]["head"] or not git_ok(
                Path(root) / name, "merge-base", "--is-ancestor", commit, code[name]["head"])
                for name, commit in heads.items()):
            row["delivery"] = "reviewed commits need current proof"
        else:
            row["delivery"] = "reviewed commits present"
        number = str(run["rounds"]["build"])
        gate = run_dir(root, run["id"]) / f"gate-{number}.json"
        if run.get("gate_sha", {}).get(number) == _file_sha(gate) and gate.is_file():
            report = read_json(gate)
            tested = report.get("checkout", {})
            if not report["ok"]:
                row["gate"] = "failed at delivery"
            elif all(tested.get(name, {}).get("head") == commit for name, commit in heads.items()):
                row["gate"] = "passed at delivery"
            else:
                row["gate"] = "historical pass needs commit proof"
    return {"contract": revision, "checkout": code, "tickets": deliveries,
            "dependency_issues": list(T.dependency_issues(feature, cfg))}


def work_queue(root, cfg, tickets, latest):
    blocked = {path for path, t in tickets.items() if delivery_problem(root, cfg, t, tickets, latest)}
    for ticket in T.frontier(root, cfg, tickets=tickets.values(), include_delivered=True):
        plan = K.plan(root, ticket, tickets, latest, cfg["status"])
        if plan is not None and not blocked.intersection(plan["stacked_on"]):
            yield ticket, plan


def recovery_plan_matches(source, ticket, prior, claimed):
    if "plan_revision" in prior:
        return prior["plan_revision"] == T.plan_revision(ticket, ticket.contract)
    # Older archives only pin the claimed file. Undo the Factory's terminal comment to check it.
    marker = f"  Factory run `{prior['id']}`."
    newline = "\r\n" if "\r\n" in source else "\n"
    digest = prior.get("ticket_sha")
    for entry in re.finditer(r"(?m)^- factory, [^\r\n]*\r?\n(?:  [^\r\n]*\r?\n)*", source):
        if marker not in entry[0].splitlines():
            continue
        prefix = source[:entry.start()].rstrip("\r\n")
        for plan in (prefix, prefix.removesuffix(newline * 2 + "## Comments")):
            if T.plan_sha(plan) == ticket.plan_sha and any(
                    _sha(T.status_text(plan + ending, claimed)) == digest for ending in ("", newline, newline * 2)):
                return True
    return False


def recovery_checkout(root, prof, prior, stack):
    repos, branch, bases = prior.get("repos"), prior.get("branch"), prior.get("base")
    targets = target_refs(prof)
    if not isinstance(repos, list) or not repos or not all(isinstance(n, str) and n in targets for n in repos):
        raise FactoryError("The archived build has no valid set of candidate repos.")
    if not isinstance(bases, dict) or set(repos) != bases.keys() or len(repos) != len(bases):
        raise FactoryError("The archived build has no complete set of pinned bases.")
    rx = prof["conventions"].get("branch_regex")
    if (not isinstance(branch, str) or not branch or (rx and not re.match(rx, branch)) or
            not git_ok(root, "check-ref-format", f"refs/heads/{branch}")):
        raise FactoryError("The archived build has no valid candidate branch.")
    if targets != prior.get("target_refs"):
        raise FactoryError("The configured repo targets changed since the archived run.")
    observed = dict(prior.get("reviewed_heads") or {})
    if reports := prior.get("gate_sha"):
        # A recorded checkout can establish ancestry, even when its gate was red.
        number = max(reports, key=int)
        report = run_dir(root, prior["id"]) / f"gate-{number}.json"
        gate = _json_or_none(report) if _file_sha(report) == reports[number] else None
        token = prior.get("gate_token", {}).get(number)
        if not token or not isinstance(gate, dict) or gate.get("token") != token or gate.get("checkout_changed"):
            raise FactoryError("The archived gate cannot establish the last candidate checkout.")
        for name in repos:
            worktree = gate.get("checkout", {}).get(name, {})
            if worktree.get("branch") != branch or worktree.get("files") != {} or not worktree.get("head"):
                raise FactoryError(f"repo {name}: the last archived gate has no clean candidate checkout.")
            observed[name] = worktree["head"]
    if problem := preflight(root, prof):
        raise FactoryError(problem)
    checkout = repo_checkout(root, prof)
    if any(s["files"] for s in checkout.values()):
        raise FactoryError("Every configured checkout must be clean before recovery.")
    heads, target_heads, has_diff = {}, {}, False
    for name, target in targets.items():
        repo = Path(root) / name
        if (repo.resolve() != repo or not repo.is_relative_to(root) or
                git(repo, "rev-parse", "--show-toplevel") != str(repo)):
            raise FactoryError(f"repo {name}: expected a configured local Git checkout.")
        for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
            if (repo / git(repo, "rev-parse", "--git-path", operation)).exists():
                raise FactoryError(f"repo {name}: a Git operation is in progress ({operation}).")
        tip = target_heads[name] = git(repo, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}")
        base = stack["stack_bases"].get(name, {}).get("head", tip)
        if not git_ok(repo, "merge-base", "--is-ancestor", tip, base):
            raise FactoryError(f"repo {name}: target {target} no longer underlies the stacked base {base}.")
        head = checkout[name]["head"]
        if name not in repos:
            if head != base:
                raise FactoryError(f"repo {name}: check out its current effective base {base} before recovery.")
            continue
        if bases[name] != base or prior.get("research_bases", {}).get(name, base) != base:
            raise FactoryError(f"repo {name}: current effective base differs from the archived base {bases[name]}.")
        if checkout[name]["branch"] != branch:
            raise FactoryError(f"repo {name}: check out candidate branch {branch} before recovery.")
        if problem := branch_problem(root, name, branch, base, target, observed.get(name)):
            raise FactoryError(problem)
        if G.gitlinks(repo, base, head) or G.gitlinks(repo, "--cached"):
            raise FactoryError(f"repo {name}: candidate changes integration-owned gitlinks.")
        files = G.changed_files(root, prior, name, head)
        if name == "." and any(path_has_prefix(f, p) for f in files for p in (prof["tracker"]["root"], ".factory")):
            raise FactoryError("The candidate changes the tracker or Factory files.")
        has_diff |= bool(files)
        heads[name] = head
    if not has_diff:
        raise FactoryError("The candidate has no changes beyond its pinned bases.")
    check_gate_inputs(root, prof)
    return heads, target_heads, checkout


def recover(root, rid):
    """Adopt a checked-out candidate through a new claim and the standard build lifecycle."""
    with state_lock(root, wait=False) as acquired:
        if not acquired or state(root).get("active") or pending_claims(root):
            raise FactoryError("Factory is busy or has an unfinished run. Continue it with `factory next` first.")
        profile_sha = P.sha(root) if P.path(root).is_file() else None
        prof = P.load(root)
        cfg = tracker_cfg(prof)
        statuses = cfg["status"]
        directory = run_dir(root, rid)
        prior = _json_or_none(directory / "run.json")
        if (not isinstance(prior, dict) or prior.get("id") != rid or prior.get("type") != "ticket" or
                not prior.get("ended") or prior.get("outcome") != "needs-human" or prior.get("stage") != "needs-human" or
                prior.get("pending") or "before_claim" in prior or directory == runs_dir(root) / rid):
            raise FactoryError(f"{rid} is not a finished, archived needs-human ticket run.")
        ticket = T.find(root, cfg, prior.get("ticket_ref", ""))
        if ticket is None or ticket.path != prior.get("ticket") or ticket.effort != prior.get("effort"):
            raise FactoryError("The archived ticket no longer matches the tracker.")
        path = Path(root) / ticket.path
        if (path.resolve() != path or directory.resolve() != directory or not directory.is_relative_to(root) or
                directory != archive_path(root, prof, prior) or (directory / "run.json").is_symlink()):
            raise FactoryError("The archived ticket or run has an invalid path.")
        history = all_runs(root)
        latest = {r["ticket"]: r for r in history if r.get("ticket")}
        if latest[ticket.path]["id"] != rid or any(r.get("recovered_from") == rid for r in history):
            raise FactoryError(f"{rid} has already been superseded or recovered.")
        if ticket.status != statuses["needs_human"] or ticket.type not in cfg["build_types"]:
            raise FactoryError(f"{ticket.ref} must still be a build ticket in {statuses['needs_human']} status.")
        try:
            source = path.read_bytes().decode("utf-8")
            tickets = {t.path: t for t in T.load(root, cfg)}
            if (ticket.contract != prior.get("contract") or ticket.contract != T.contract_revision(root, cfg, ticket.effort)
                    or ticket.effort in T.contract_issues(root, cfg, tickets.values())):
                raise FactoryError("The feature contract or its ticket revisions changed.")
            if (ticket.ui_proof not in (None, "screenshots") or T.awaiting_plan(ticket, cfg) or
                    not recovery_plan_matches(source, ticket, prior, statuses["claimed"])):
                raise FactoryError("The archived ticket plan or its approval cannot be verified against the current ticket.")
            stack = K.plan(root, ticket, tickets, latest, statuses)
            if (stack is None or K.rejected_base(prior, tickets, latest, statuses) or
                    any(prior.get(k, {}) != v for k, v in stack.items()) or
                    any(delivery_problem(root, cfg, tickets[p], tickets, latest) for p in stack["stacked_on"])):
                raise FactoryError("The archived ticket's dependency stack changed or is no longer valid.")
            heads, target_heads, checkout = recovery_checkout(root, prof, prior, stack)
            branch, repos, bases = prior["branch"], prior["repos"], prior["base"]
            for name in repos:
                owners = [r for r in history if r.get("branch") == branch and name in r.get("repos", [])]
                if owners[-1]["id"] != rid:
                    raise FactoryError(f"repo {name}: the archived run no longer owns branch {branch}.")
            brief = result(root, prior, "research")
            if (verdict(brief) != "READY" or line_field(brief, "BRANCH") != branch or
                    [n.strip().strip("`") for n in line_field(brief, "REPOS").split(",") if n.strip()] != repos):
                raise FactoryError("The archived run has no valid research brief for this candidate.")
            if json.loads(T.header(brief, "BASES") or "null") != bases:
                raise FactoryError("The archived research brief no longer matches the candidate bases.")
            if (P.sha(root) != profile_sha or _file_sha(path) != ticket.revision or _sha(source) != ticket.revision):
                raise FactoryError("The profile or ticket changed during recovery preflight.")
        except (FactoryError, OSError, ValueError) as e:
            command = factory_command("next", "--ticket", ticket.ref)
            raise FactoryError(f"{e} For a fresh run, reconcile and reopen the ticket, then use `{command}`.") from e
        run = ticket_run(root, prof, ticket, {**stack, "queue_mode": False})
        run.update(stage="build", repos=repos, branch=branch, base=bases, research_bases=bases,
                   recovered_from=rid, recovery_heads=heads, recovery_targets=target_heads,
                   difficulty=prior.get("difficulty"), spawn_ids={"research": 0}, profile_sha=profile_sha)
        store_result(root, run["id"], "research", 0, brief, "inherited", **{"from": rid})
        run["recovery_ui"] = bool(prior.get("ui_skill_round") or declared_ui(root, run) or ui_paths_changed(root, prof, run))
        write_feedback(root, run, f"This run adopted the candidate from `{rid}`. Check its existing diff against "
                       "the approved ticket and brief, address any remaining issues, and report the full change. "
                       "Fresh gates and review will follow.\n\nPrior stop:\n\n" + prior.get("finish_reason", ""))
        event(run, "recovered", source=rid, heads=heads)
        save_claim(root, prof, run, source, checkout=checkout)
        try:
            set_active(root, run["id"])
        except OSError as e:
            raise FactoryError(f"Recovery {run['id']} was prepared but could not be activated: {e}. Retry `factory next`.") from e
        return {"run": run["id"], "recovered_from": rid, "ticket": ticket.ref, "heads": heads}


def delivery_problem(root, cfg, ticket, tickets, latest):
    statuses = cfg["status"]
    run = latest.get(ticket.path, {})
    if ticket.status != statuses["ready"] or run.get("outcome") != "delivered":
        return None
    base = K.rejected_base(run, tickets, latest, statuses)
    if base:
        return f"Base ticket {tickets[base].ref if base in tickets else base} was rejected or replaced. Review this stack before reopening."
    if run.get("contract") != T.contract_revision(root, cfg, ticket.effort):
        return "This delivery used a previous feature contract. Review the branch against the current contract."
    if T.awaiting_plan(ticket, cfg):
        return "The issue plan changed after approval. Review the delivery before reopening."
    return None


def confirm_merge(root, name, confirmation=None):
    if confirmation is not None and (not confirmation.strip() or not confirmation.isprintable()):
        raise FactoryError("Supply a one-line confirmation identifying the reviewed change and its merge evidence.")
    with state_lock(root):
        prof = P.load(root)
        cfg = tracker_cfg(prof)
        ticket = T.find(root, cfg, name)
        tickets, latest = ticket_history(root, cfg)
        if ticket is None:
            raise FactoryError(f"Unknown ticket {name}.")
        run = latest.get(ticket.path, {})
        if ticket.status != cfg["status"]["ready"] or run.get("outcome") != "delivered":
            raise FactoryError(f"{name} has no delivery awaiting merge confirmation.")
        if problem := delivery_problem(root, cfg, ticket, tickets, latest):
            raise FactoryError(problem)
        d = run_dir(root, run["id"])
        number = str(run["rounds"]["build"])
        gate = d / f"gate-{number}.json"
        proof = read_json(gate) if _file_sha(gate) == run.get("gate_sha", {}).get(number) else None
        targets = run.get("target_refs", target_refs(prof))
        heads = run.get("reviewed_heads", {})
        if not proof or not proof.get("ok") or any(proof.get("checkout", {}).get(n, {}).get("head") != sha
                                                   for n, sha in heads.items()):
            raise FactoryError(f"{name}'s reviewed commits lack matching gate evidence.")
        observations = []
        for repo, commit in heads.items():
            if commit == run["base"].get(repo):
                continue
            target = targets.get(repo)
            if not target:
                raise FactoryError(f"{repo} has no integration target for this delivery.")
            path = Path(root) / repo
            tip = git(path, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}", check=False) or None
            observed = tip and git_ok(path, "merge-base", "--is-ancestor", commit, tip)
            if not observed and not confirmation:
                raise FactoryError(f"repo {repo}: reviewed commit {commit} is not visible on {target}. "
                                   "For a squash, rebase or other confirmed merge, supply --confirmation with evidence.")
            observations.append({"repo": repo, "reviewed": commit, "target": target, "target_head": tip,
                                 "proof": "ancestry" if observed else "operator"})
        if not observations:
            raise FactoryError(f"{name} has no changed repo with reviewed commits.")
        receipt = "Merge confirmed " + json.dumps({"run": run["id"], "repos": observations, "confirmation": confirmation})
        path = Path(root) / ticket.path
        if _file_sha(path) != ticket.revision:
            raise FactoryError(f"{name} changed while verifying the merge. Retry after reviewing the ticket.")
        if receipt not in path.read_text():
            T.comment(root, ticket.path, receipt)
        done = cfg["status"]["done"]
        T.set_status(root, ticket.path, "done" if "done" in done else done[0])
        return {"ticket": ticket.ref, "run": run["id"], "repos": observations}


def park_deliveries(root, cfg, tickets, latest):
    for path, ticket in tickets.items():
        reason = delivery_problem(root, cfg, ticket, tickets, latest)
        if reason:
            T.set_status(root, path, cfg["status"]["parked"])
            T.comment(root, path, reason)
            ticket.status = cfg["status"]["parked"]


def board(root, effort=None):
    """Project the tracker and queue into review and work columns without changing either."""
    cfg = tracker_cfg(P.load(root))
    status = cfg["status"]
    tickets, latest = ticket_history(root, cfg)
    ready = {t.path for t, _ in work_queue(root, cfg, tickets, latest)}
    stale = T.contract_issues(root, cfg, tickets.values())
    active = state(root).get("active")
    active_run = _json_or_none(runs_dir(root) / active / "run.json") if active else None
    columns = {name: [] for name in ("Draft", "Plan review", "Backlog", "In progress", "Awaiting agent result", "Paused",
                                    "Ready for code review", "Needs attention", "Done / closed")}
    for t in tickets.values():
        if t.type not in cfg["build_types"] or (effort is not None and t.effort != effort):
            continue
        note = delivery_problem(root, cfg, t, tickets, latest)
        if t.status in status["done"]:
            column = "Done / closed"
        elif t.status == status["claimed"]:
            if active_run and active_run.get("ticket") == t.path:
                stage = run_status(root, active_run)
                if active_run.get("paused"):
                    column, note = "Paused", stage
                elif stage.startswith("awaiting"):
                    column, note = "Awaiting agent result", stage
                else:
                    column, note = "In progress", stage
            else:
                column, note = "Needs attention", "Claimed without an active factory run"
        elif t.status in (status["needs_human"], status["parked"]) or note:
            column = "Needs attention"
        elif t.status == status["ready"]:
            column = "Ready for code review"
        elif t.status in ("draft", status["needs_info"]):
            column = "Draft"
        elif t.effort in stale or T.awaiting_plan(t, cfg):
            column = "Plan review"
            if t.effort in stale:
                note = "Reconcile the current contract"
            elif t.status == status["plan_changes"]:
                note = "Changes requested in Plannotator"
        elif t.status in status["queue"]:
            column = "Backlog"
            note = None if t.path in ready else "Waiting for dependencies or a runnable branch"
        else:
            column = "Draft"
        columns[column].append({"ref": t.ref, "path": t.path, "title": t.title, "status": t.status, "note": note})
    return columns


def next_action(root, force_ticket=None, *, learn_only=False):
    with state_lock(root, wait=False) as acquired:
        if not acquired:
            return {"action": "STOP", "reason": "Another factory command is updating this project. Retry after it returns."}
        note = []
        act = _next_action(root, force_ticket, note, learn_only)
        if note:
            act["note"] = " ".join(note)
        return act


def _next_action(root, force_ticket, note, learn_only):
    prof = P.load(root)
    cfg = tracker_cfg(prof)
    for _ in range(50):
        rid = state(root).get("active")
        if rid:
            run = load_run(root, rid)
            if learn_only and run["type"] != "learn":
                return {"action": "STOP", "reason": "A ticket run is active. Continue it with /factory:run."}
            act = None
            if not run.get("ended"):
                if force_ticket:
                    try:
                        chosen = T.find(root, cfg, force_ticket)
                    except FactoryError as e:
                        return {"action": "STOP", "reason": str(e)}
                    if chosen is None or run.get("ticket") != chosen.path:
                        active = run.get("ticket_ref") or run["id"]
                        return {"action": "STOP", "reason": f"Run {active} is active. Finish it before starting {force_ticket}."}
                if "before_claim" in run:
                    try:
                        act = complete_claim(root, prof, cfg, run)
                    except OSError as e:
                        return {"action": "STOP", "reason": f"Could not claim {run['ticket_ref']}: {e}. Retry factory next."}
                if act is None:
                    act = advance_learn(root, prof, run) if run["type"] == "learn" else advance(root, prof, run)
                save_run(root, run)
            if act:
                return act
            if not run.get("ended"):
                return {"action": "STOP", "reason": f"Run {rid} stopped in unknown stage {run['stage']!r}."}
            if run["type"] == "ticket":
                try:
                    archive_run(root, prof, run)
                    finalize_ticket(root, cfg, run)
                except OSError as e:
                    return {"action": "STOP", "reason": f"Could not finish storing run {rid}: {e}. Retry factory next."}
            set_active(root, None)
            if run.get("queue_mode") is False:
                return {"action": "IDLE", "summary": status_lines(root)}
            continue
        if learn_only:
            return {"action": "IDLE", "summary": status_lines(root)}
        pending = pending_claims(root)
        if len(pending) > 1:
            return {"action": "STOP", "reason": "Multiple unconfirmed ticket runs: " + ", ".join(pending)}
        if pending:
            set_active(root, pending[0])
            continue
        tickets, latest = ticket_history(root, cfg)
        park_deliveries(root, cfg, tickets, latest)
        if not force_ticket:
            pending = S.pending_signals(root)
            if pending and not factory_commit():
                note[:] = ["learning skipped: the Factory runtime has no source Git commit"]
            elif pending and dirty_paths(PLUGIN_ROOT):
                note[:] = ["learning skipped: the factory checkout has uncommitted changes"]
            elif pending:
                key, evidence = pending[0]
                return start_learn(root, prof, key, evidence)
        queue = work_queue(root, cfg, tickets, latest)
        try:
            chosen = T.find(root, cfg, force_ticket) if force_ticket else None
        except FactoryError as e:
            return {"action": "STOP", "reason": str(e)}
        if force_ticket and chosen is None:
            return {"action": "STOP", "reason": f"Unknown ticket {force_ticket}"}
        if chosen:
            stale = T.contract_issues(root, cfg, tickets.values()).get(chosen.effort)
            if stale:
                return {"action": "STOP", "reason": f"Update these tickets to the current feature contract: {', '.join(stale)}"}
            if chosen.type in cfg["build_types"] and T.awaiting_plan(chosen, cfg):
                return {"action": "STOP", "reason": f"{chosen.ref} needs Plannotator plan approval."}
            entry = next((pair for pair in queue if pair[0].path == chosen.path), None)
            if entry is None:
                return {"action": "STOP", "reason": f"{chosen.ref} is not runnable. Check its status and dependencies."}
            if entry[1]["stacked_on"]:
                return {"action": "STOP", "reason": f"{chosen.ref} needs confirmed merges for its dependencies before a single-ticket run. "
                        "Confirm the delivered dependencies or run the queue to build on reviewed branches."}
        else:
            entry = next(queue, None)
        if entry is None:
            return {"action": "IDLE", "summary": status_lines(root)}
        ticket, plan = entry
        plan["queue_mode"] = not force_ticket
        force_ticket = None
        if ticket.ui_proof not in (None, "screenshots"):
            return {"action": "STOP", "reason": f"{ticket.ref}: use 'UI-Proof: screenshots' for required visual evidence."}
        blocked = preflight(root, prof)
        if blocked:
            return {"action": "STOP", "reason": blocked}
        try:
            run = new_run(root, prof, ticket, plan)
            set_active(root, run["id"])
        except (FactoryError, OSError) as e:
            return {"action": "STOP", "reason": str(e)}
        if unbound := P.unbound_commands(prof):
            verify = factory_command("verify", "--no-setup", "--gate")
            note.append(f"Gate baselines lack command proof: {', '.join(unbound)}. "
                        f"After the run, use `{verify} <id>` on the base checkout to record it.")
    raise FactoryError("next_action looped 50 times; inspect .factory/state.json")


def record(root, rid, stem, spawn, text):
    """Fallback when the hook did not store a result: only for the awaited spawn of a pending stem."""
    with state_lock(root):
        run = load_run(root, rid)
        if stem not in run["pending"].values() or run.get("spawn_ids", {}).get(stem) != spawn:
            raise FactoryError(f"{stem} #{spawn} is not an awaited result of run {rid}; nothing recorded")
        existing = result_path(root, run, stem)
        if existing and (_json_or_none(existing.with_suffix(".prov.json")) or {}).get("via") == "hook":
            return
        store_result(root, rid, stem, spawn, text, "record")
        event(run, "recorded-by-orchestrator", stem=stem, spawn=spawn)
        save_run(root, run)


def release(root, rid, stem):
    """Human only: drop a started agent that will never deliver, so the next action starts it once more."""
    with state_lock(root):
        run = load_run(root, rid)
        if run.get("ended"):
            raise FactoryError(f"run {rid} has already finished")
        if state(root).get("active") != rid or stem not in run["pending"].values():
            raise FactoryError(f"{stem} is not pending in active run {rid}.")
        run["pending"] = {k: v for k, v in run["pending"].items() if v != stem}
        run.setdefault("spawn_ids", {})[stem] = None      # a late result of the released agent never counts
        event(run, "released-by-human", stem=stem)
        save_run(root, run)


def set_pause(root, rid, paused):
    with state_lock(root):
        run = load_run(root, rid)
        if state(root).get("active") != rid or run.get("ended") or run["stage"] != "build":
            raise FactoryError(f"Run {rid} has no active build to pause or resume.")
        if paused and not run["pending"]:
            raise FactoryError(f"Run {rid} has no pending builder to pause.")
        if bool(run.get("paused")) != paused:
            run["paused"] = paused
            event(run, "paused-by-human" if paused else "resumed-by-human")
            save_run(root, run)


def wait_agents(root, rid, wait=540, poll=5):
    """Block until every started agent's result is proven, up to `wait` seconds. Re-reads the run on every poll."""
    deadline = time.time() + wait
    while True:
        with state_lock(root):
            run = load_run(root, rid)
            if run.get("paused"):
                return "PAUSED"
            missing = [f"{s}#{run.get('spawn_ids', {}).get(s)}" for s in run["pending"].values()
                       if not overdue(root, run, s) and result(root, run, s) is None]
        if not missing:
            return "DONE"
        if time.time() >= deadline:
            return "RUNNING " + " ".join(missing)
        time.sleep(poll)


def gate(root, rid, wait=540, poll=5):
    """Start the gate runner detached (if not running) and wait for this round's result (matching token)."""
    proc = None
    with state_lock(root):
        run = load_run(root, rid)
        if run.get("ended"):
            path = latest_gate(root, run)
            if not path:
                raise FactoryError(f"run {rid} has no gate report")
            report = read_json(path)
            return ("PASS" if report["ok"] else "FAIL") + "\n" + gate_digest(report)
        n = str(run["rounds"]["build"])
        token = run.get("gate_token", {}).get(n)
        filename = f"gate-{n}.json"
        out = runs_dir(root) / rid / filename
        report = _json_or_none(out)
        if token and isinstance(report, dict) and report.get("token") == token:
            return ("PASS" if report["ok"] else "FAIL") + "\n" + gate_digest(report)
        if run["stage"] != "gate":
            raise FactoryError(f"Run {rid} has no current gate report for build round {n}.")
        if not token:
            raise FactoryError(f"Run {rid} is not waiting for a gate in build round {n}.")
        work_lock.reject_outer_lock(work_lock.lock_path())
        out.unlink(missing_ok=True)
        lock = out.with_suffix(".lock")
        log = out.parent / "gate-runner.log"
        owner = lock.read_text().strip() if lock.is_file() else ""
        portable_running = owner.isdecimal() and _alive(int(owner))
        unit = None
        if owner in ("heavy", "heavy-retry") or (not portable_running and heavy.slice_group() is not None):
            unit = f"factory-gate-{token}.service"
            if owner != "heavy":
                atomic_write_text(lock, "heavy")
                try:
                    if owner != "heavy-retry" or not gate_service_running(unit):
                        if owner == "heavy-retry":
                            heavy.slice_group(required=True)
                        heavy.start_gate_service(unit, root, rid, token, log)
                except FactoryError as error:
                    atomic_write_text(lock, "heavy-retry")
                    raise FactoryError(f"Cannot start gate service {unit} in {heavy.SLICE}: {error}") from error
        elif not portable_running:
            with log.open("a") as output:
                proc = subprocess.Popen([sys.executable, str(FACTORY_BIN), "--root", str(root), "gate-run", rid, token],
                                        cwd=root, stdout=output, stderr=output, stdin=subprocess.DEVNULL, start_new_session=True)
            atomic_write_text(lock, str(proc.pid))
    deadline = time.monotonic() + wait
    while True:
        with state_lock(root):
            current = load_run(root, rid)
            report = _json_or_none(run_dir(root, rid) / filename)
            if isinstance(report, dict) and report.get("token") == token:
                if proc is not None:
                    proc.poll()
                return ("PASS" if report["ok"] else "FAIL") + "\n" + gate_digest(report)
            if current.get("ended") or str(current["rounds"]["build"]) != n or current.get("gate_token", {}).get(n) != token:
                return "SUPERSEDED"
            if unit and not gate_service_running(unit):
                atomic_write_text(lock, "heavy-retry")
                raise FactoryError(f"Gate service {unit} stopped without a report. See {log} and "
                                   f"journalctl --user-unit {unit}. Run factory gate again to retry in {heavy.SLICE}.")
            if proc is not None and proc.poll() is not None:
                raise FactoryError(f"The gate runner failed before writing a report. See {log}.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "RUNNING"
        time.sleep(min(poll, remaining))


def gate_service_running(unit):
    return heavy.unit_properties(unit, "ActiveState")["ActiveState"] not in ("inactive", "failed")


def _alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def gate_run(root, rid, token=None):
    with work_lock.acquire() as lock_fd:
        _gate_run(root, rid, token, lock_fd)


def _gate_run(root, rid, token, lock_fd):
    prof = P.load(root)
    run = load_run(root, rid)
    if run.get("ended"):
        raise FactoryError(f"run {rid} has already finished")
    n = run["rounds"]["build"]
    if run["stage"] != "gate" or not token or token != run.get("gate_token", {}).get(str(n)):
        raise FactoryError(f"Gate round {n} of run {rid} is no longer active.")
    checkout = repo_checkout(root, prof)
    results = []
    profile_matches = P.sha(root) == run["profile_sha"]
    problem = build_checkout_problem(root, prof, run) if profile_matches else ".factory/profile.json changed during the run"
    problem = problem or build_evidence_problem(root, run)
    if not problem and run.get("factory_identity") and run["factory_identity"] != factory_identity():
        problem = "The loaded Factory runtime differs from this run's recorded identity."
    if not problem and changed_contract(root, prof, run):
        problem = run["finish_reason"]
    problems = [problem] if problem else G.check_conventions(root, prof, run, run["repos"])
    if not problem:
        touched = G.touched_repos(root, prof, run)
        if not touched:
            problems.append("no commits on the run branch in any repo")
        for name in touched:
            for g in G.gates_for(prof, name, G.changed_files(root, run, name, checkout[name]["head"])):
                results.append(G.run_gate(root, g, runs_dir(root) / rid / f"gate-{n}" / f"{g['id'].replace(':', '_')}.log",
                                          lock_fd=lock_fd))
        problems += [p for p in G.check_conventions(root, prof, run, run["repos"]) if p not in problems]
    if not profile_matches or P.sha(root) != run["profile_sha"]:
        problems.append(".factory/profile.json changed during the run")
    after = repo_checkout(root, prof)
    changed = [name for name, before in checkout.items() if after[name] != before]
    if changed:
        problems.append("checkout changed while the gates ran: " + ", ".join(changed))
    ok = not problems and all(r["ok"] is True for r in results)      # a skipped gate is not a pass
    with state_lock(root):
        current = load_run(root, rid)
        if current["stage"] == "gate" and current["rounds"]["build"] == n and current.get("gate_token", {}).get(str(n)) == token:
            write_json(runs_dir(root) / rid / f"gate-{n}.json", {"ok": ok, "problems": problems, "results": results, "t": now(),
                                                               "token": token, "checkout": checkout, "checkout_changed": changed,
                                                               "base": run["base"], "ui_preflight": run.get("ui_preflight", {})})


def status_lines(root):
    rows = []
    runs = all_runs(root)
    for r in runs[-15:]:
        rows.append(f"{r['id']}  {r.get('ticket_ref') or r.get('signal')}  {r['stage']}  "
                    f"build rounds {r['rounds'].get('build')}  {run_status(root, r)}")
        if r.get("type") == "learn" and r.get("finish_reason"):
            rows.append("  " + r["finish_reason"].splitlines()[0][:300])
    if P.path(root).is_file():
        cfg = tracker_cfg(P.load(root))
        tickets = T.load(root, cfg)
        for effort, stale in T.contract_issues(root, cfg, tickets).items():
            rows.append(f"{effort}: feature contract needs reconciliation in {', '.join(stale)}")
        rows.extend(T.dependency_issues(tickets, cfg))
        active = state(root).get("active")
        claims = {r.get("ticket") for r in runs if r["id"] == active or ("before_claim" in r and not r.get("ended"))}
        for ticket in tickets:
            if (ticket.status == cfg["status"]["claimed"] and ticket.type in cfg["build_types"] and
                    ticket.path not in claims):
                rows.append(f"{ticket.ref}: claimed without an active factory run")
    return "\n".join(rows) or "no runs yet"


def run_status(root, run):
    if run.get("outcome"):
        return run["outcome"]
    missing = [f"{stem}#{run.get('spawn_ids', {}).get(stem)}" for stem in run["pending"].values()
               if result_path(root, run, stem) is None]
    prefix = "paused" if run.get("paused") else ""
    if missing:
        return (prefix + " " if prefix else "") + "awaiting " + ", ".join(missing) + " (agent liveness unknown)"
    return prefix or "ready to advance"
