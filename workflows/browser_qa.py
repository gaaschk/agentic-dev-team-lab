"""Trusted browser gate for the bundled fictional loan sample only."""
import ast
import hashlib
from io import BytesIO
from pathlib import Path
import re
import shutil
import subprocess
import symtable
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from examples.loan_browser_pilot import CREW_CONTRACT
from team_agents.candidate_store import candidate_digest
from team_agents.qa_verify import _materialize

CHECKER = Path(__file__).resolve().parents[1] / "examples/loan_browser_pilot/check.cjs"
PYTHON_IMAGE = "python:3.12-slim-bookworm"
BROWSER_IMAGE = "lab-loan-browser:1.58.2"
LIMITS = ("--pull=never", "--read-only", "--cap-drop=all", "--security-opt=no-new-privileges",
          "--pids-limit=192", "--cpus=1", "--log-driver=none",
          "--tmpfs=/tmp:rw,nosuid,nodev,size=128m")
SCOPE = "Host-owned Chromium lifecycle check of the fictional loan app; no deployment checks."
RESTART_STEPS = ("staff sign-in after restart", "persisted balance after restart", "payment replay after restart")
STEPS = {
    "before": ("borrower isolation", "borrower draft view", "borrower submits draft",
               "borrower submission persists", "staff approval and funding",
               "staff first payment", "staff payment persistence", "staff payment replay",
               "borrower cannot post payment"),
    "after": RESTART_STEPS,
    "replacement": (*RESTART_STEPS, "replacement records second payment"),
    "rollback": (*RESTART_STEPS, "rollback replays replacement payment"),
}
STEP_OWNERS = {
    "application did not start": ("web",),
    "borrower isolation": ("web",),
    "borrower draft view": ("intake", "web"),
    "borrower submits draft": ("intake", "web"),
    "borrower submission persists": ("intake", "web"),
    "staff approval and funding": ("funding", "web"),
    "staff first payment": ("servicing", "web"),
    "staff payment persistence": ("servicing", "web"),
    "staff payment replay": ("servicing", "web"),
    "borrower cannot post payment": ("web",),
    "staff sign-in after restart": ("web",),
    "persisted balance after restart": ("funding", "servicing", "web"),
    "payment replay after restart": ("servicing", "web"),
    "replacement records second payment": ("servicing", "web"),
    "rollback replays replacement payment": ("servicing", "web"),
}



STEP_HINTS = {
    "staff payment persistence": ("The payment form redirected, but the funded page did not show the "
                                  "expected balance and one payment. Commit the caller's successful SQLite "
                                  "transaction before redirecting, and read from the same database."),
}


BROWSER_DIAGNOSTICS = {
    "diagnostic:login-form": "The browser could not load the login form or select the required demo role.",
    "diagnostic:login-post": ("The browser did not receive a valid POST /login response. With BaseHTTPRequestHandler, "
                              "send the HTTP status before Set-Cookie and Location headers."),
    "diagnostic:login-redirect": "POST /login must return a 302 or 303 redirect to /applications/1.",
    "diagnostic:login-session": "The login redirect did not leave a browser session cookie.",
    "diagnostic:login-page": ("POST /login redirected correctly, but GET /applications/1 never returned "
                              "an HTTP response. Check the authenticated page handler and the peer schema "
                              "initializers, including servicing.init_schema(db)."),
    "diagnostic:login-status": "The signed-in application page returned the wrong visibility status for this role.",
    "diagnostic:application-fields": ("The visible application page must include exactly one visible element "
                                       "each with IDs status, balance-cents, and payment-count. Render the "
                                       "value alone in each element; place labels and units outside."),
    "diagnostic:application-status": ("The visible status element did not show the expected application state. "
                                        "Unpack intake.get_application(db, id) as (id, borrower, status), "
                                        "and read the third field, not the numeric ID."),
    "diagnostic:application-payments": ("The visible balance-cents or payment-count element did not show the "
                                          "expected whole-number value. Check the ledger and Web rendering."),
    "diagnostic:application-labels": ("The correct application values are present, but the field text includes labels. "
                                        "Render only the value inside #status, #balance-cents, and #payment-count. "
                                        "Move labels outside those elements without changing Intake or the ledger."),
    "diagnostic:action-button": ("The required enabled button with its exact accessible name was not found. "
                                 "Use Submit application, Approve application, Release funds, or Record payment "
                                 "for the applicable step and render it for the authorized role only."),
    "diagnostic:action-post": "The click did not complete an HTTP POST to the exact form route in the brief.",
    "diagnostic:action-response": "The form POST did not return a 302 or 303 on the expected path.",
    "diagnostic:action-redirect": "The form POST redirected but did not land on lowercase /applications/1.",
}
BROWSER_DIAGNOSTIC_OWNERS = {
    "diagnostic:login-page": ("web", "servicing"),
    "diagnostic:application-fields": ("web",),
    "diagnostic:application-labels": ("web",),
    "diagnostic:action-button": ("web",),
    "diagnostic:action-post": ("web",),
    "diagnostic:action-redirect": ("web",),
}


_MODULE_TABLE = re.compile(
    r"""\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+["`\[]?(?:intake|funding|servicing)["`\]]?\s*\.\s*"""
    r"""["`\[]?(?:applications|releases|payments)\b""", re.IGNORECASE)


_ESCAPED_FORM_ATTR = re.compile(
    r"""<(?:form|select|option|input|button|div|span)\b[^<>\n]{0,1000}\s"""
    r"""(?:name|id|method|action|value|type)\s*=\s*\\["']""", re.IGNORECASE)


def _unbound_session_line(text):
    """Find a session reference with no Python binding without importing the demo."""
    try:
        table = symtable.symtable(text, "app.py", "exec")
    except (SyntaxError, ValueError, RecursionError):
        return None
    scopes = list(table.get_children())
    pending = list(scopes)
    while pending:
        children = pending.pop().get_children()
        scopes.extend(children)
        pending.extend(children)
    bindings = [scope.lookup("session") for scope in (table, *scopes) if "session" in scope.get_identifiers()]
    if any(symbol.is_global() and (symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace())
           for symbol in bindings):
        return None
    return next((scope.get_lineno() for scope in scopes if "session" in scope.get_identifiers()
                 and scope.lookup("session").is_global() and scope.lookup("session").is_referenced()), None)


def _uncommitted_bootstrap_line(source):
    """Recognize the demo's legacy shared connection, seed, and nested BEGIN pattern."""
    connected, seeded = set(), {}
    for statement in source.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
            if isinstance(target, ast.Name):
                connected.discard(target.id)
                seeded.pop(target.id, None)
                if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                        and isinstance(value.func.value, ast.Name) and value.func.value.id == "sqlite3"
                        and value.func.attr == "connect" and len(value.args) == 1
                        and all(k.arg in {"check_same_thread", "timeout"} for k in value.keywords)):
                    connected.add(target.id)
        if isinstance(statement, (ast.With, ast.Try, ast.TryStar, ast.If, ast.For, ast.While, ast.Match)):
            # A structured checkout may manage transactions itself; don't guess.
            names = {node.id for node in ast.walk(statement) if isinstance(node, ast.Name)}
            connected.difference_update(names)
            for name in names:
                seeded.pop(name, None)
        if not isinstance(statement, ast.Expr) or not isinstance(call := statement.value, ast.Call):
            continue
        if not isinstance(fn := call.func, ast.Attribute) or not isinstance(fn.value, ast.Name):
            continue
        receiver = fn.value.id
        if (receiver == "intake" and fn.attr == "seed_initial_draft" and len(call.args) == 1
                and isinstance(db := call.args[0], ast.Name) and db.id in connected):
            seeded[db.id] = statement.lineno
        elif fn.attr in {"commit", "rollback", "close"}:
            seeded.pop(receiver, None)
    for node in ast.walk(source):
        if (isinstance(node, ast.Call) and isinstance(fn := node.func, ast.Attribute)
                and isinstance(fn.value, ast.Name) and fn.value.id in seeded and fn.attr == "execute"
                and node.args and isinstance(sql := node.args[0], ast.Constant) and isinstance(sql.value, str)
                and sql.value.strip().upper().rstrip(";") in {"BEGIN", "BEGIN TRANSACTION", "BEGIN IMMEDIATE",
                                                              "BEGIN EXCLUSIVE", "BEGIN DEFERRED"}):
            return seeded[fn.value.id]
    return None


def _schema_contract_checks(files, owners=("intake", "funding", "servicing", "web")):
    """Confirm pinned structural contracts without importing candidate code."""
    by_path = {f["path"]: f["content"] for f in files}
    checks = []
    for owner in owners:
        path = "app.py" if owner == "web" else owner + ".py"
        try:
            source = ast.parse(by_path[path])
        except (KeyError, SyntaxError, ValueError, RecursionError):
            source = None
        if owner != "web" and (source is None or not any(
                isinstance(node, ast.FunctionDef) and node.name == "init_schema" for node in source.body)):
            checks.append({"name": f"{owner} schema contract", "owners": [owner], "status": "FAIL",
                           "reason": (f"{path} must define top-level init_schema(db) using the shared SQLite "
                                      "connection. Create the crew-owned tables before Web serves a request.")})
        if source is not None and any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"execute", "executemany", "executescript"} and node.args
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                and _MODULE_TABLE.search(node.args[0].value) for node in ast.walk(source)):
            checks.append({"name": f"{owner} shared SQLite tables", "owners": [owner], "status": "FAIL",
                           "reason": (f"{path} uses a Python module name as a SQLite schema. Use unqualified "
                                      "applications, releases and payments in the shared database, not "
                                      "intake.applications, funding.releases or servicing.payments.")})
        if owner == "web" and source is not None and any(
                isinstance(node, ast.Constant) and isinstance(node.value, str)
                and _ESCAPED_FORM_ATTR.search(node.value) for node in ast.walk(source)):
            checks.append({"name": "web HTML attribute quoting", "owners": ["web"], "status": "FAIL",
                           "reason": ("app.py emits literal backslashes before HTML attribute quotes. "
                                      'Use ordinary HTML such as <select name="role"> in the response, '
                                      "with no literal backslashes. Fix the Web markup only.")})
        if owner == "web" and source is not None and (line := _unbound_session_line(by_path[path])) is not None:
            checks.append({"name": "web session binding", "owners": ["web"], "status": "FAIL",
                           "reason": (f"app.py scope at line {line} reads session without a Python binding. "
                                      "Get the authenticated server-side session in that scope or pass it explicitly "
                                      "from the request handler. Do not change role or access checks.")})
        if owner == "web" and source is not None and (line := _uncommitted_bootstrap_line(source)) is not None:
            checks.append({"name": "web startup transaction", "owners": ["web"], "status": "FAIL",
                           "reason": (f"app.py seeds the draft at line {line} on a shared connection, then starts "
                                      "an explicit BEGIN on that connection. Commit startup schema and seed writes "
                                      "before serving requests. Keep peer modules and login behavior unchanged.")})
    return checks


def _container_source_mode(member):
    # The container app runs unprivileged; a private host umask must not hide
    # generated sources from it. The source mount itself remains read-only.
    member.mode = 0o755 if member.isdir() else 0o644
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


class BrowserUnavailable(Exception):
    pass


def _docker(*args, timeout=15, check_stop=lambda: None, stdin=None):
    """Call Docker directly and poll cancellation even during the browser check."""
    binary = shutil.which("docker")
    if not binary:
        raise BrowserUnavailable("Docker is not installed.")
    deadline = monotonic() + timeout
    with subprocess.Popen([binary, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL) as process:
        try:
            while True:
                check_stop()
                try:
                    out, _ = process.communicate(input=stdin, timeout=min(.25, max(.01, deadline - monotonic())))
                    return process.returncode, out.decode(errors="replace").strip()
                except subprocess.TimeoutExpired:
                    stdin = None  # communicate retains the pending input after a timeout.
                    if monotonic() >= deadline:
                        raise BrowserUnavailable("The isolated browser runtime timed out.") from None
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


class LoanBrowserSuite:
    owners = {"intake", "funding", "servicing", "web"}
    handoffs = (("funding", "servicing",
                 "funding.opening_principal(db, application_id) returns integer cents from the "
                 "authoritative release record, or None before release; servicing must use that read."),)
    design_contracts = (
        ("web", "Avery can submit only her own draft using a server-side borrower session. "
                "The other borrower cannot view or mutate Avery’s application (403 or 404), "
                "and staff can view it. Approval, release, and payment are staff-only. Do not let a staff-only mutation "
                "rule disable borrower submission. The web crew owns the app.py bootstrap and "
                "routes, using the peer operations for changes to persisted loan state. "
                "Read status from the third field of intake.get_application(db, id). Render one visible "
                "element each with the exact IDs status, balance-cents, and payment-count on the application "
                "page. Keep text labels and units outside those elements; before funding show 0 and 0."),
    )
    required_artifacts = {"web": ("app.py",), "intake": ("intake.py",),
                          "funding": ("funding.py",), "servicing": ("servicing.py",)}
    delivery_contract_revision = "fictional-loan-shared-sqlite-v4"

    def delivery_issues(self, owner, files):
        if owner not in self.owners:
            return []
        return [check["reason"] for check in _schema_contract_checks(files, (owner,))]

    fixed_product_scope = True
    progress_repair_rounds = 3
    pinned_contract = CREW_CONTRACT
    scope = SCOPE

    def _images(self, check_stop):
        images = []
        for tag in (PYTHON_IMAGE, BROWSER_IMAGE):
            code, image = _docker("image", "inspect", "--format", "{{.Id}}", tag, check_stop=check_stop)
            if code or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise BrowserUnavailable(f"Start local Docker and prepare {tag} for browser QA.")
            images.append(image)
        return images

    def runtime_problem(self):
        try:
            self._images(lambda: None)
        except (BrowserUnavailable, OSError) as exc:
            return str(exc)
        return None

    def run(self, files, *, check_stop=lambda: None):
        return self._run(files, check_stop=check_stop)

    def rehearse_rollback(self, base, replacement, *, check_stop=lambda: None):
        """Install B and restore A in a disposable environment, with one test DB."""
        if candidate_digest(base) == candidate_digest(replacement):
            raise ValueError("A rollback rehearsal needs two distinct releases.")
        report = self._run(base, replacement=replacement, check_stop=check_stop)
        report["rollback_verified"] = report["verdict"] == "PASS"
        return report

    @property
    def digest(self):
        return hashlib.sha256(b"loan-browser-v3\0" + CHECKER.read_bytes()).hexdigest()

    def _run(self, files, *, replacement=None, check_stop):
        identifiers = {
            "candidate_digest": candidate_digest(files),
            "suite_digest": self.digest,
        }

        def evidence(status, reason, owners=None, progress=0):
            return {**identifiers, "browser_progress": progress, "verdict": {"PASS": "PASS", "FAIL": "CHANGES_REQUIRED",
                     "NOT_RUN": "NOT_RUN"}[status], "checks": [
                         {"name": "Fictional loan browser lifecycle", "owners": sorted(self.owners if owners is None else owners),
                          "status": status, "reason": reason}]}

        releases = {"base": files}
        phases = [("before", "base"), ("after", "base")]
        if replacement is not None:
            releases["replacement"] = replacement
            phases = [("before", "base"), ("replacement", "replacement"), ("rollback", "base")]
            identifiers["release_order"] = [candidate_digest(releases[release]) for _, release in phases]
        if any(not any(f["path"] == "app.py" for f in release) for release in releases.values()):
            return evidence("FAIL", "Missing app.py, the web crew's entry point.", ("web",))
        for release, candidate in releases.items():
            if checks := _schema_contract_checks(candidate):
                if replacement is not None:
                    identifiers["completed_releases"] = []
                    for check in checks:
                        check["reason"] += f" Invalid {release} release."
                return {**identifiers, "browser_progress": -len(checks),
                        "verdict": "CHANGES_REQUIRED", "checks": checks}
        prefix = "lab-loan-" + uuid4().hex
        anchor, app, browser, data, source = (
            f"{prefix}-{part}" for part in ("net", "app", "browser", "db", "source"))
        cleanup = []

        def docker(*args, **kwargs):
            return _docker(*args, check_stop=check_stop, **kwargs)

        def require(*args, **kwargs):
            code, out = docker(*args, **kwargs)
            if code:
                raise BrowserUnavailable("The isolated browser runtime could not start.")
            return out

        try:
            images = self._images(check_stop)
            identifiers.update(python_image=images[0], browser_image=images[1])
            with TemporaryDirectory(prefix="lab-browser-") as temp:
                archive = BytesIO()
                with tarfile.open(fileobj=archive, mode="w") as tar:
                    for release, candidate in releases.items():
                        source_dir = Path(temp) / release
                        _materialize({"files": candidate}, source_dir)
                        tar.add(source_dir, arcname=release, filter=_container_source_mode)
                # No host paths are mounted. The anchor keeps capped storage
                # and an isolated loopback alive across the app restart.
                for volume, opts in ((data, "size=32m,uid=1000,gid=1000,mode=0700"),
                                     (source, "size=16m,mode=0755")):
                    cleanup.append(("volume", "rm", volume))
                    require("volume", "create", "--driver", "local", "--opt", "type=tmpfs",
                            "--opt", "device=tmpfs", "--opt", f"o={opts},nosuid,nodev,noexec", volume)
                cleanup.append(("rm", "-f", anchor))
                require("run", "-d", "--name", anchor, *LIMITS, "--network=none",
                        "--memory=96m", "--mount", f"type=volume,src={data},dst=/data,volume-nocopy",
                        "--mount", f"type=volume,src={source},dst=/candidate,volume-nocopy",
                        "--entrypoint", "python3", images[0], "-c", "import time; time.sleep(360)")
                require("exec", "-i", anchor, "tar", "-x", "-C", "/candidate", "-f", "-",
                        "--no-same-owner", stdin=archive.getvalue())
                completed_releases = []
                for phase, release in phases:
                    cleanup.append(("rm", "-f", app))
                    require("run", "-d", "--name", app, *LIMITS, "--network", f"container:{anchor}",
                            "--memory=160m", "--user=1000:1000", f"--workdir=/candidate/{release}",
                            "--env", "LAB_DEMO_DB=/data/loan.sqlite3", "--env", "PYTHONDONTWRITEBYTECODE=1",
                            "--mount", f"type=volume,src={data},dst=/data,volume-nocopy",
                            "--mount", f"type=volume,src={source},dst=/candidate,readonly,volume-nocopy",
                            "--entrypoint", "python3", images[0], "-B", "app.py")
                    cleanup.append(("rm", "-f", browser))
                    code, out = docker("run", "-i", "--rm", "--name", browser, *LIMITS,
                        "--network", f"container:{anchor}", "--memory=640m", "--shm-size=128m",
                        "--user=1000:1000", "--env", "HOME=/tmp",
                        "--entrypoint", "node", images[1], "-", phase, timeout=75,
                        stdin=CHECKER.read_bytes())
                    steps = out.splitlines()
                    expected = STEPS[phase]
                    if code >= 125 or code < 0:
                        raise BrowserUnavailable("The isolated Chromium container could not run.")
                    if not steps or steps[0] != "browser started":
                        raise BrowserUnavailable("Chromium could not start.")
                    diagnostic_code = steps[-1] if steps[-1] in BROWSER_DIAGNOSTICS else None
                    diagnostic = BROWSER_DIAGNOSTICS.get(diagnostic_code, "")
                    steps = tuple(steps[1:-1] if diagnostic else steps[1:])
                    if code or steps != expected:
                        if steps != expected[:len(steps)]:
                            raise BrowserUnavailable("The trusted browser checker returned an invalid stage trace.")
                        step = steps[-1] if steps else "application did not start"
                        reason = f"Browser check failed: {step}."
                        if step in STEP_HINTS:
                            reason += " " + STEP_HINTS[step]
                        if replacement is not None:
                            identifiers["completed_releases"] = completed_releases
                            reason += f" Rehearsal stopped on the {release} release."
                        # Progress is only derived from trusted, fixed browser stage symbols.
                        offset = len(STEPS["before"]) if phase != "before" else 0
                        observed = expected.index(step) + 1 if step in expected else 0
                        diagnostic_rank = (list(BROWSER_DIAGNOSTICS).index(diagnostic_code) + 1
                                           if diagnostic else len(BROWSER_DIAGNOSTICS) + 1)
                        rank = (offset + observed) * 20 + (diagnostic_rank if observed else 0)
                        owners = BROWSER_DIAGNOSTIC_OWNERS.get(
                            diagnostic_code, ("web",) if (diagnostic_code or "").startswith("diagnostic:login-")
                            else STEP_OWNERS[step])
                        return evidence("FAIL", f"{reason} {diagnostic}" if diagnostic else reason,
                                        owners, progress=rank)
                    completed_releases.append(candidate_digest(releases[release]))
                    require("rm", "-f", app)
                if replacement is not None:
                    identifiers["completed_releases"] = completed_releases
                    return evidence("PASS", "The isolated replacement and rollback preserved both payments, including the write made on the replacement.")
                return evidence("PASS", "Submission, approval, funding, payment, and replay passed after restart.")
        except (BrowserUnavailable, OSError) as exc:
            return evidence("NOT_RUN", str(exc))
        finally:
            for command in reversed(list(dict.fromkeys(cleanup))):
                try:
                    _docker(*command, timeout=8)
                except (BrowserUnavailable, OSError):
                    pass
