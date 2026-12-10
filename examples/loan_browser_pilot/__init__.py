"""A small fictional browser build with a separately maintained release check."""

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
  staff) and a button named Sign in. Successful login redirects to /applications/1.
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
