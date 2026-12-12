# Connectors and private instances

[Back to the README](../README.md)

## Queue an explicitly labeled GitHub issue

The GitHub connector is off by default. To enable it on an operator-controlled
deployment, configure one public repository with `LAB_GITHUB_TASK_REPOSITORY`
(owner/repo) and set `LAB_GITHUB_WEBHOOK_SECRET` in the private service config.
Use the same high-entropy secret in GitHub and subscribe to Issues with a JSON
body. Deliver only to the intended `/connectors/github/webhook` endpoint using
HTTPS. The opt-in label defaults to `agentic-team` and is configurable with
`LAB_GITHUB_TASK_LABEL`. See [GitHub's signature validation reference](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).

The host validates the signature before processing, accepts only a public issue
from the configured repo carrying the opt-in label, and deduplicates both
deliveries and issue numbers. Open **Queued GitHub tasks** in New Project to
review them. The queue stores only the issue reference and title. It does not
pass issue bodies to agents, start a run, write to GitHub or send to Slack.

## Send product decisions to a private Slack DM

The Slack connector is off by default. In a private service config, explicitly
set the Slack app's bot token and signing secret as LAB_SLACK_BOT_TOKEN and
LAB_SLACK_SIGNING_SECRET, and the approved workspace and operator as
LAB_SLACK_TEAM_ID and LAB_SLACK_OWNER_ID. Configure the /crew-answer command to
POST to /connectors/slack/answer over HTTPS. The bot uses auth.test,
conversations.open (im:write), and chat.postMessage (chat:write). See [Slack's
signing reference](https://docs.slack.dev/authentication/verifying-requests-from-slack).

Only the host's accepted product questions are eligible. The bridge verifies
the bot's workspace and opens a DM for the configured owner. Signed responses
must come from that same owner, workspace, and the recorded DM, and must be
fresh. A reference is single-use through the existing Inbox decision write;
duplicate callbacks never start a second run. If Slack cannot confirm delivery,
the original Inbox item still works and the bridge does not blindly resend.
Slack credentials are never sent to agents.

## Keep webhook ingress separate from the operator UI

The optional `LAB_CONNECTOR_INGRESS_PORT` opens a second **loopback** listener
on a different port when a supported connector is configured. A separately
approved HTTPS proxy can forward only to this port. It accepts only POSTs to
the exact GitHub webhook and Slack answer paths. Signature validation and
replay protections still run in the normal handlers. The Dev Team UI, run
state, history, Inbox, task listings, and artifact routes are not served on
this port. Leave it unset until a private connector trial is approved.
Never forward the normal operator port to the public internet.

## Check connector configuration without turning anything on

Run `python scripts/serve.py --config path/to/service.json --check --report`
with the service's Python environment. It reports whether GitHub and Slack
settings are off, incomplete, or configured, and whether separate ingress or
optional staging login is configured. It does not open a listener, make an
external request, print repositories or credentials, or verify delivery. A
live trial still needs an explicitly approved repository, workspace, operator,
and HTTPS route to the dedicated listener.

## Protect a private staging instance

A separate `LAB_INSTANCE_DATA` staging instance can use optional HTTP Basic
authentication. Set a distinct `LAB_INSTANCE_ACCESS_TOKEN` in each instance's
private 0600 JSON service config. Generate it with
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Open the exact
loopback IP and port from the config and sign in as `operator`. If using SSH
forwarding, match the loopback address and port at both ends.

This token is not passed to tools or model providers. Leave connectors off and
never expose this listener to the public internet. It is a single-operator
staging login, not SaaS authentication or tenant isolation on a shared server.
Existing services without the option are unchanged.

## Run two independent local instances

One Dev Team web instance accepts one active project at a time. Feature crews
within a project can already work in parallel. To stage separate projects on
one computer, create an existing, distinct mode-0700 directory per instance
and use its own private service config. Set `LAB_INSTANCE_DATA` to that absolute
directory and `LAB_PORT` to a different loopback port in each config. Start
each with `python scripts/serve.py --config /path/to/its-private-config.json`.

An opt-in instance keeps its project history, Inbox, checkpoints, candidate
downloads, connector queue, run scratch space, and crew memory in its own
directory. Two serving processes cannot claim the same directory. It accepts
Feature Crews only and does not accept an arbitrary output path or permit
unrestricted host shell access. The default existing service and saved data
are unchanged, and GitHub and Slack connectors remain off in these staging
instances. This is process and storage separation for trusted local
operators, not authentication or isolation between untrusted customers.
Do not expose these staging instances to the network.
