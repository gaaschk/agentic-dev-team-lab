# Mac mini service

This installs a launchd system service that starts at boot, runs as the installing
user (not root), restarts after process failure, and prevents idle system sleep
while running. No MacBook connection or logged-in mini desktop is needed after
installation. FileVault may require a local unlock after reboot before macOS can
start services. After a restart, an interrupted Feature Crews run can continue under
its own run ID with **Resume** in Previous projects (see
[Feature Crews](feature-crews.md#feature-crews-in-the-web-ui)). A sequential release
run has no checkpoint, so start it again with **Run again**.

## First installation

From the MacBook, connect with `ssh -t kevingaasch@192.168.4.23`. On the mini:

```sh
mkdir -p ~/Services
git clone https://github.com/gaaschk/agentic-dev-team-lab.git ~/Services/agentic-dev-team-lab
cd ~/Services/agentic-dev-team-lab
python3 scripts/install_macos_service.py
```

Use a supported Python 3.10+ installation; the existing code uses modern type
syntax. The installer creates a virtual environment, installs Flask, requests the
router URL and hidden API key when no private config exists, validates startup,
and requests sudo only to install the system service. The router must be reachable
from the mini independently of the MacBook. A localhost router URL now means the
mini itself. Check with `curl -f http://127.0.0.1:5050/` on the mini after install.

Configuration is private JSON at
`~/Library/Application Support/AgenticDevTeam/service.json` with mode 0600.
Do not put secrets in launchd plists or shell history. The app keeps project
history and retained candidates in the checkout's `.agents/`; the service does not
copy historical projects from another machine. Back up the whole `.agents/`
directory. This remains a single-user, single-active-run application.

## Open from the MacBook

```sh
ssh -N -L 5050:127.0.0.1:5050 kevingaasch@192.168.4.23
```

Then open http://127.0.0.1:5050. If local port 5050 is already occupied, use
`-L 5051:127.0.0.1:5050` and open port 5051. Closing this tunnel only disconnects
the browser; work continues on the mini. The app binds to loopback and has no
authentication layer: do not expose it directly to the LAN or internet.

## Operations and updates

Inspect `sudo launchctl print system/com.gaasch.agentic-dev-team`. Logs are in
`~/Library/Logs/AgenticDevTeam/service.log` and `service-error.log`; monitor disk
growth and rotate logs while the service is stopped. Before updating, finish or
stop the active run in the UI, back up `.agents/` and private config, and record
`git rev-parse HEAD` as the rollback commit. Then:

```sh
cd ~/Services/agentic-dev-team-lab
git status --short
git pull --ff-only origin main
python3 scripts/install_macos_service.py
curl -f http://127.0.0.1:5050/
```

The installer preserves existing configuration and replaces only this service.
After updating, confirm the displayed revision, run a small synthetic task with
smart-auto, verify candidate downloads after a service restart, then disconnect
the MacBook and confirm the task continues from another client or the service log.
This is a staging checklist, not a claim these checks already ran.

Stop: `sudo launchctl bootout system/com.gaasch.agentic-dev-team`.
Restart: `sudo launchctl kickstart -k system/com.gaasch.agentic-dev-team` (interrupts
any active task). To roll back, stop the service, check out the recorded previous
commit, reinstall its dependencies, and bootstrap the installed plist with
`sudo launchctl bootstrap system /Library/LaunchDaemons/com.gaasch.agentic-dev-team.plist`.
Preserve history/config throughout. If rolling back to code without `scripts/serve.py`,
use the prior startup method; this service cannot run a missing entry point.
