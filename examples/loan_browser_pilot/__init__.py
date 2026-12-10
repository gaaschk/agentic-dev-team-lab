"""A small fictional browser build with a separately maintained release check."""

# Integration contract for this example only. It fixes interface choices,
# not the implementation or which profiles the PM assigns.
CREW_CONTRACT = (
    "app.py alone owns HTTP, server-side demo sessions and SQLite transaction boundaries. "
    "It invokes the modules below using one stdlib sqlite3.Connection. Use the exact form "
    "routes in the browser acceptance contract; there is no JSON API. Only Avery can "
    "submit Avery's draft. Staff alone approve, release, and post payments.",
    "The host supplies LAB_DEMO_DB in a writable isolated volume. Each module exposes "
    "init_schema(db) -> None using CREATE TABLE IF NOT EXISTS. app.py calls all three "
    "schema functions, then intake.seed_initial_draft(db) -> None on each startup. "
    "Seeding inserts only if absent and never resets an existing application. "
    "There is one SQLite database with unqualified tables applications, releases and payments. "
    "Use FROM applications or UPDATE applications, never intake.applications, funding.releases, "
    "servicing.payments, or SQLite ATTACH. Python module names are not database namespaces.",
    "intake.py owns applications(id INTEGER PRIMARY KEY, borrower TEXT NOT NULL, "
    "status TEXT NOT NULL) and creates/drafts application 1 for Avery. "
    "get_application(db, application_id) returns (id, borrower, status) or None. "
    "submit_application(db, application_id, borrower) -> bool transitions only the "
    "matching borrower's Draft application to Submitted. Return False without changes otherwise.",
    "funding.py owns releases(application_id INTEGER PRIMARY KEY, principal_cents INTEGER NOT NULL). "
    "approve_application(db, application_id) -> bool allows Submitted to Approved only. "
    "release_funds(db, application_id) -> bool changes Approved to Funded and inserts "
    "one authoritative 10000-cent release record. Invalid or repeated actions do not change DB state. "
    "opening_principal(db, application_id) -> int | None reads the release record.",
    "servicing.py owns payments(application_id INTEGER NOT NULL, payment_id TEXT NOT NULL, "
    "amount_cents INTEGER NOT NULL, PRIMARY KEY(application_id, payment_id)). "
    "payment_summary(db, application_id) -> (balance_cents, payment_count) computes balance "
    "from funding.opening_principal minus recorded payments; no release gives (0, 0). "
    "record_payment(db, application_id, payment_id, amount_cents) -> bool inserts only "
    "a positive amount on a funded application with available balance. Identical replay "
    "succeeds without another row; conflicting replay is refused.",
    "The modules use parameterized SQLite statements, do not commit independently, "
    "and do not open a separate DB. app.py wraps successful actions in transactions "
    "and redirects successful form posts to the application page.",
)


BRIEF = """Build a fictional, offline lending web app. Do not use real customer data,
external services, JavaScript, a JSON API, or a CLI-only UI. Use Python's standard
library, one SQLite database, server-rendered HTML and ordinary form submissions.

## Backlog and crew boundaries
1. intake: Own the initial draft and borrower submission. Seed application 1 for Avery; another demo borrower Robin cannot read it.
2. funding: Own staff approval, funding and the authoritative opening-principal read for servicing.
   Depends on: intake
3. servicing: Own payment posting, outstanding balance and duplicate-payment protection.
   Depends on: funding
4. web: Own app.py, shared session identity, route dispatch and database bootstrap. Call the other crews' code, don't duplicate it.
   Depends on: intake, funding, servicing

## Shared requirements
Run python3 app.py with no arguments, listen on 127.0.0.1:8080, and use the
SQLite path in LAB_DEMO_DB. Apply idempotent schema/bootstrap on every restart.
All demo accounts and data are fictional. Set server-side identity through the
login form; accept only a server-side session for authorization. All GETs are
read-only except session loading. Do not trust identity from request headers or
from a borrower ID supplied with a protected action. Only staff approve, fund,
and post payments. Persist updates in transactions. Use integer cents.
The funding crew publishes funding.opening_principal(db, application_id),
returning integer cents from the authoritative release record or None before
release. Servicing uses that function; it must not copy the principal from a draft.

## Browser acceptance contract
- GET /login offers a form with a select named role (values borrower, other_borrower,
  staff) and a button named Sign in. Successful login sends the HTTP redirect
  status before Set-Cookie and Location headers and redirects to /applications/1.
- GET /applications/1 is unavailable (403 or 404) to the other borrower, and
  visible to Avery and staff. The page has visible elements with IDs status,
  balance-cents and payment-count. Status text: Draft, Submitted, Approved, Funded.
  After funding the page reports balance 10000 and payment count 0.
- Avery's draft page has a Submit application button posting to /applications/1/submit.
- Staff sees Approve application, then Release funds, posting to
  /applications/1/approve and /applications/1/release respectively.
- Staff can record payment on the funded page with inputs named payment_id and
  amount_cents and a Record payment button posting to /applications/1/payments.
  A 2500-cent payment brings balance to 7500 and payment count to 1. A repeat of
  the same payment ID and amount changes neither value. Avery can read but cannot
  post payments. The paid state and replay protection survive app restart.
- Each successful action redirects back to the application page. No network
  calls or credentials are needed. A release is fictional and never moves money.
"""
