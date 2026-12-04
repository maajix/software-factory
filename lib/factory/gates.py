"""Deterministic gates: run profile commands, parse runner summaries, check conventions on a diff."""
import fnmatch
import ipaddress
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .util import dirty_paths, git, git_ok

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Summary lines of the runners the example project uses. Counts are summed over every summary line found,
# because composite scripts (test:system) print one summary per runner invocation.
SUMMARY_LINES = [
    re.compile(r"^\s*Tests:?\s+(?P<body>.*\d+\s+(passed|failed).*)$"),           # vitest, jest
    re.compile(r"^=*\s*(?P<body>(\d+\s+\w+,?\s*)+)\s+in\s+[\d.]+\s*s\b.*$"),        # pytest
]


UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in ")
UNITTEST_RESULT = re.compile(r"(OK|FAILED|NO TESTS RAN)(?: \(([^)]*)\))?")
UNITTEST_DOTS = re.compile(r"^[.sx]+(?=\Z|\nSlowest test durations\n)", re.MULTILINE)
UNITTEST_VERBOSE = re.compile(
    r"^\w+ \([\w.<>]+\)(?:\n[^\n]+)? \.\.\. (ok|expected failure|skipped .+)$", re.MULTILINE,
)


def _unittest_passes(lines, skipped, expected_failures):
    progress = "\n".join(lines)
    dots = UNITTEST_DOTS.search(progress)
    if dots:
        passes, skips, expected = (dots[0].count(mark) for mark in ".sx")
    else:
        results = UNITTEST_VERBOSE.findall(progress)
        passes = results.count("ok")
        skips = sum(result.startswith("skipped ") for result in results)
        expected = results.count("expected failure")
    return passes if (skips, expected) == (skipped, expected_failures) else 0


def parse_summary(output):
    """{'passed','failed','errors'} summed over all runner summary lines, or None if none found."""
    counts, found = {"passed": 0, "failed": 0, "errors": 0}, False
    lines = ANSI.sub("", output).splitlines()
    unittest_start = 0
    for i, line in enumerate(lines):
        ran = UNITTEST_RAN.match(line)
        if not ran:
            continue
        for later in lines[i + 1:i + 4]:
            if UNITTEST_RAN.match(later):
                break
            result = UNITTEST_RESULT.fullmatch(later.rstrip())
            if not result:
                continue
            stats = {key.strip(): int(value) for key, value in re.findall(r"([a-z ]+)=(\d+)", result[2] or "")}
            failed = stats.get("failures", 0) + stats.get("unexpected successes", 0)
            errors = stats.get("errors", 0)
            skipped = stats.get("skipped", 0)
            expected_failures = stats.get("expected failures", 0)
            total = int(ran[1])
            passed = max(0, total - failed - errors - skipped - expected_failures)
            # A fixture skip appears in the outcome counts without increasing testsRun.
            if result[1] == "OK" and skipped and i > unittest_start and lines[i - 1] == "-" * 70:
                observed = _unittest_passes(lines[unittest_start:i - 1], skipped, expected_failures)
                if observed <= total - expected_failures:
                    passed = max(passed, observed)
            counts["failed"] += failed
            counts["errors"] += errors
            counts["passed"] += passed
            found = True
            break
        unittest_start = i + 1
    for line in lines:
        for rx in SUMMARY_LINES:
            m = rx.match(line)
            if not m:
                continue
            body = m.group("body")
            for key, words in (("passed", "passed"), ("failed", "failed"), ("errors", "errors?")):
                n = re.search(rf"(\d+)\s+{words}\b", body)
                if n:
                    counts[key] += int(n.group(1))
                    found = True
            break
    return counts if found else None


def missing_requirements(requires, *, lock_fd=None):
    missing = []
    for req in requires or []:
        if req == "docker":
            if not shutil.which("docker") or subprocess.run(
                    ["docker", "info"], capture_output=True, timeout=20,
                    pass_fds=() if lock_fd is None else (lock_fd,)).returncode:
                missing.append("docker (daemon not reachable)")
        elif not shutil.which(req):
            missing.append(req)
    return missing


def run_gate(root, gate, log_path, timeout=None, *, lock_fd=None):
    """Run one gate command without a pipe and evaluate its configured requirements."""
    missing = missing_requirements(gate.get("requires"), lock_fd=lock_fd)
    base = {"id": gate["id"], "cmd": gate["cmd"], "repo": gate["repo"]}
    if missing:
        return {**base, "status": "skipped", "ok": None, "reason": "missing: " + ", ".join(missing)}
    start = time.time()
    cwd = Path(root) / gate["repo"]
    env = None
    if lock_fd is not None:
        override = os.environ.get("HEAVY_LOCK")
        same_lock = not override
        if override:
            try:
                same_lock = os.path.samestat((cwd / override).stat(), os.fstat(lock_fd))
            except OSError:
                pass
        # heavy can enter its slice while Factory owns the same lock.
        if same_lock:
            env = {**os.environ, "HEAVY_LOCK_HELD": "1"}
    try:
        r = subprocess.run(gate["cmd"], shell=True, cwd=cwd, capture_output=True,
                           text=True, timeout=timeout or gate.get("timeout", 1800), env=env,
                           pass_fds=() if lock_fd is None else (lock_fd,))
        out, code = (r.stdout or "") + (r.stderr or ""), r.returncode
    except subprocess.TimeoutExpired as e:
        out, code = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""), "timeout"
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    Path(log_path).write_text(out)
    counts = parse_summary(out)
    ok = code == 0
    if gate.get("expect_tests") and ok:
        ok = bool(counts) and counts["passed"] > 0 and counts["failed"] == 0 and counts["errors"] == 0
    if ok and gate.get("expect_proof") is True:
        lines = [line for line in r.stdout.split("\n") if line.startswith("Proof:")]
        line = lines[0] if len(lines) == 1 else ""
        marker, _, observation = line.partition(" ")
        if marker == "Proof:" and observation.strip() and observation.isprintable() and len(observation.encode()) <= 240:
            base["proof"] = observation
        else:
            ok = False
            base["reason"] = "Expected one stdout line starting with 'Proof: ' and a nonblank printable payload up to 240 UTF-8 bytes."
    tail = "\n".join(ANSI.sub("", out).rstrip().splitlines()[-40:])
    return {**base, "status": "pass" if ok else "fail", "ok": ok, "exit": code, "counts": counts,
            "seconds": round(time.time() - start, 1), "log": str(log_path), "tail": tail}


# ---- convention checks on the run's branch -------------------------------------------------------

ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "127.0.0.0/8", "0.0.0.0/32", "255.255.255.255/32", "169.254.0.0/16", "224.0.0.0/4")]
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
EMAIL = re.compile(r"[\w.+-]+@((?:[\w-]+\.)+[A-Za-z]{2,})")
SAFE_MAIL_DOMAINS = ("example.com", "example.org", "example.net", ".test", ".invalid", ".localhost", ".example")
SKIP_FILES = ("pnpm-lock.yaml", "package-lock.json", "uv.lock", "yarn.lock", ".svg", ".png", ".jpg", ".pdf")


def tenant_data_hits(diff_text, allow=()):
    """Added lines that carry a public IPv4 or a real-looking e-mail address."""
    hits, current, in_hunk = [], None, False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current, in_hunk = None, False
        elif line.startswith("@@ "):
            in_hunk = True
        elif not in_hunk and line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            continue
        if not current or current.endswith(SKIP_FILES) or not line.startswith("+"):
            continue
        added = line[1:]
        for ip in IPV4.findall(added):
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if ip not in allow and not any(addr in n for n in ALLOWED_NETS):
                hits.append(f"{current}: public IP {ip}")
        for m in EMAIL.finditer(added):
            domain = m.group(1).lower()
            if m.group(0) not in allow and not domain.endswith(SAFE_MAIL_DOMAINS) and domain not in SAFE_MAIL_DOMAINS:
                hits.append(f"{current}: e-mail address at {domain}")
    return hits


def gitlinks(repo, *revisions, check=True):
    entries = iter(git(repo, "diff", "--raw", "-z", "--no-renames", "--ignore-submodules=none",
                       *revisions, "--", check=check).split("\0"))
    return {path: meta for meta, path in zip(entries, entries) if "160000" in meta.lstrip(":").split()[:2]}


def check_conventions(root, profile, run, repos):
    """List of failure strings for the touched repos; empty means the conventions hold."""
    conv, problems = profile.get("conventions", {}), []
    tracker_root = profile.get("tracker", {}).get("root", "docs/issues")
    branch_rx = re.compile(conv["branch_regex"]) if conv.get("branch_regex") else None
    commit_rx = re.compile(conv["commit_regex"]) if conv.get("commit_regex") else None
    for name in repos:
        repo = Path(root) / name
        base = run["base"][name]
        branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if branch != run["branch"]:
            problems.append(f"{name}: on branch {branch}, expected {run['branch']}")
        if branch_rx and not branch_rx.match(run["branch"]):
            problems.append(f"{name}: branch name {run['branch']} does not match {conv['branch_regex']}")
        dirty = dirty_paths(repo, (tracker_root, ".factory") if name == "." else ())
        if dirty:
            problems.append(f"{name}: uncommitted changes left: {', '.join(dirty[:8])}")
        for subject in git(repo, "log", "--format=%s", f"{base}..HEAD").splitlines():
            if commit_rx and not commit_rx.match(subject):
                problems.append(f"{name}: commit subject '{subject}' does not match {conv['commit_regex']}")
        for path in gitlinks(repo, base, "HEAD"):
            problems.append(f"{name}: changes the submodule pointer {path} (integration owns submodule pointers)")
        for path in changed_files(root, run, name, "HEAD"):
            if any(fnmatch.fnmatch(path, pat) for pat in conv.get("forbidden_paths", [])):
                problems.append(f"{name}: changes the protected file {path}")
        diff = git(repo, "diff", "-U0", f"{base}..HEAD")
        for hit in tenant_data_hits(diff, profile.get("tenant_data_allow", [])):
            problems.append(f"{name}: possible tenant data, {hit}")
    return problems


def touched_repos(root, profile, run):
    """Repos whose run branch has commits beyond its recorded base."""
    out = []
    for name, base in run.get("base", {}).items():
        repo = Path(root) / name
        branch = f"refs/heads/{run['branch']}"
        if git_ok(repo, "rev-parse", "--verify", branch) and git(repo, "rev-list", "--count", f"{base}..{branch}") != "0":
            out.append(name)
    return out


def changed_files(root, run, name, head=None):
    revision = head or f"refs/heads/{run['branch']}"
    return git(Path(root) / name, "diff", "--name-only", f"{run['base'][name]}..{revision}").splitlines()


def gates_for(profile, repo, files):
    """Fast gates always; slow gates only when a changed file matches one of their path globs."""
    out = []
    for g in profile["gates"]:
        if g["repo"] != repo or g.get("disabled"):
            continue
        if g.get("tier", "fast") == "fast" or any(fnmatch.fnmatch(f, p) for f in files for p in g.get("paths", ["*"])):
            out.append(g)
    return out
