// Page script for templates/index.html, rendered by Jinja (see sampleBriefs).
let stages = [];
let selected = null;
let following = true;
let pendingId = null;
let answering = false;
let lastLogLength = 0;
let lastRenderedKey = null;
let lastRenderedOutput = null;
let runId = null;
let pollFailures = 0;
let gateOpener = null;  // where focus was before the gate opened; restored when it closes
let undownloadedResults = false;  // finished results on this page that were never downloaded
const downloadedRunIds = new Set();  // runs whose ZIP was downloaded in this tab

function showStartError(message) {
  const box = document.getElementById('start-error');
  box.textContent = String(message || '').replace(/\[operations\]\s*/g, '');
  box.hidden = false;
}

const sampleBriefs = {{ examples | tojson }};
const briefSelect = document.getElementById('example');
const briefInput = document.getElementById('goal');
let activeSample = '';
let customBrief = briefInput.value;
function updateBriefForm() {
  if (!activeSample) customBrief = briefInput.value;
  activeSample = briefSelect.value;
  const sample = sampleBriefs[activeSample];
  briefInput.value = sample ? sample.brief : customBrief;
  briefInput.readOnly = Boolean(sample);
  document.getElementById('brief-heading').textContent = sample ? 'Sample project brief' : 'Your project brief';
  document.getElementById('integration-checks-row').hidden = Boolean(sample);
  const note = document.getElementById('brief-note');
  note.hidden = !sample;
  note.textContent = !sample ? '' : (sample.has_checks
    ? 'Read-only sample. Its integration checks run automatically.'
    : 'Read-only sample. No bundled checks; the result will be a draft.');
}
const templateSelect = document.getElementById('saved-template');
const templateNote = document.getElementById('template-note');
let templateChecks;
let selectedGithubIssue;
const repoUrlInput = document.getElementById('repo-url');
const repoTaskHint = document.getElementById('repo-task-hint');
function clearRepoIssue() {
  selectedGithubIssue = undefined;
  repoTaskHint.hidden = true;
}
repoUrlInput.addEventListener('input', clearRepoIssue);

async function refreshTemplates() {
  try {
    const response = await fetch('/templates', {cache: 'no-store'});
    if (!response.ok) return;
    const {templates} = await response.json();
    const previous = templateSelect.value;
    templateSelect.replaceChildren(new Option('Choose a saved template', ''),
      ...templates.map(template => new Option(template.name, template.id)));
    templateSelect.value = previous;
  } catch { /* Saving or loading a template does not block custom projects. */ }
}

templateSelect.addEventListener('change', async () => {
  const id = templateSelect.value;
  templateChecks = undefined;
  templateNote.hidden = true;
  if (!id) return;
  try {
    const response = await fetch('/templates/' + encodeURIComponent(id), {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const template = await response.json();
    if (templateSelect.value !== id) return;
    briefSelect.value = template.example || '';
    updateBriefForm();
    if (!template.example) {
      briefInput.value = template.brief;
      customBrief = template.brief;
      templateChecks = template.integration_checks;
    }
    document.getElementById('autonomous').checked = false;
    document.getElementById('integration-checks').value = '';
    clearRepoIssue();
    for (const field of ['repo-url', 'repo-commit', 'repo-files']) {
      document.getElementById(field).value = '';
    }
    templateNote.textContent = templateChecks
      ? 'Loaded template and saved offline checks. Review the brief before starting.'
      : 'Loaded template. Review the brief before starting.';
    templateNote.hidden = false;
  } catch {
    if (templateSelect.value !== id) return;
    templateNote.textContent = 'Could not load this template.';
    templateNote.hidden = false;
  }
});
briefSelect.addEventListener('change', () => {
  templateSelect.value = '';
  templateChecks = undefined;
  templateNote.hidden = true;
  updateBriefForm();
});
updateBriefForm();
refreshTemplates();

async function refreshGithubTasks() {
  try {
    const response = await fetch('/connectors/github/tasks', {cache: 'no-store'});
    if (!response.ok) return;
    const {enabled, tasks} = await response.json();
    document.getElementById('github-task-list').hidden = !enabled;
    const list = document.getElementById('github-tasks');
    list.replaceChildren();
    if (enabled && !tasks.length) {
      const row = document.createElement('li');
      row.textContent = 'No labeled issues queued yet.';
      list.append(row);
    }
    for (const task of tasks) {
      const row = document.createElement('li');
      const link = document.createElement('a');
      link.textContent = '#' + task.number + ' ' + task.title;
      link.href = task.url;
      link.target = '_blank';
      link.rel = 'noopener';
      const prepare = document.createElement('button');
      prepare.type = 'button';
      prepare.textContent = 'Use for project';
      prepare.onclick = () => {
        selectedGithubIssue = task.number;
        repoUrlInput.value = task.url.slice(0, task.url.lastIndexOf('/issues/'));
        document.getElementById('repo-commit').value = '';
        document.getElementById('repo-files').value = '';
        if (briefSelect.value) {
          briefSelect.value = '';
          updateBriefForm();
        }
        templateSelect.value = '';
        templateChecks = undefined;
        templateNote.hidden = true;
        document.getElementById('repo-source').open = true;
        repoTaskHint.textContent = 'Issue #' + task.number
          + ' linked. Choose the base SHA and files, then write your brief. The issue body is not used as instructions.';
        repoTaskHint.hidden = false;
        document.getElementById('repo-commit').focus();
      };
      row.append(link, prepare);
      list.append(row);
    }
  } catch { /* No task queue is required to start a project. */ }
}

refreshGithubTasks();
const workspaceViews = [...document.querySelectorAll('[data-workspace-view]')];
let workspaceView;
const viewScroll = new Map();

function showWorkspace(id, {navigate = false, focus = false} = {}) {
  const target = workspaceViews.find(view => view.id === id) || workspaceViews[0];
  if (navigate && location.hash !== '#' + target.id) {
    history.pushState(null, '', '#' + target.id);
  }
  const changed = workspaceView !== target.id;
  if (changed && workspaceView) viewScroll.set(workspaceView, window.scrollY);
  workspaceView = target.id;
  for (const view of workspaceViews) view.hidden = view !== target;
  for (const link of document.querySelectorAll('.nav-link')) {
    const active = link.hash === '#' + target.id;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (focus) {
    const title = target.querySelector('h1');
    title.tabIndex = -1;
    title.focus({preventScroll: true});
  }
  if (changed) {
    window.scrollTo({top: viewScroll.get(target.id) || 0, behavior: 'instant'});
    if (target.id === 'history') loadHistory();
    if (target.id === 'decisions') updateInbox();
  }
}

// In-page navigation keeps the run, selected task, and unsent drafts mounted.
document.addEventListener('click', event => {
  const link = event.target.closest('a[href^="#"]');
  if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey
      || event.shiftKey || event.altKey) return;
  if (link.classList.contains('skip-link')) {
    event.preventDefault();
    document.getElementById('main').focus({preventScroll: true});
    return;
  }
  if (!workspaceViews.some(view => '#' + view.id === link.hash)) return;
  event.preventDefault();
  showWorkspace(link.hash.slice(1), {navigate: true, focus: true});
});
window.addEventListener('hashchange', () => showWorkspace(location.hash.slice(1), {focus: true}));
if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

function openCurrentRun() {
  showWorkspace('current-run', {navigate: true, focus: true});
}

function showRunView(view) {
  document.getElementById('run-timeline').hidden = view !== 'timeline';
  document.getElementById('workboard').hidden = view !== 'workboard';
  for (const button of document.querySelectorAll('[data-run-view]')) {
    button.setAttribute('aria-pressed', String(button.dataset.runView === view));
  }
}
document.querySelectorAll('[data-run-view]').forEach(button => {
  button.onclick = () => showRunView(button.dataset.runView);
});

function startButton() { return document.querySelector('#start button'); }

async function startRun() {
  startButton().disabled = true;
  document.getElementById('start-error').hidden = true;
  const goal = document.getElementById('goal').value;
  const autonomous = document.getElementById('autonomous').checked;
  const example = briefSelect.value;
  if (!example && !goal.trim()) {  // client-side: say what's missing, not a server round trip
    showStartError('Enter a project brief first.');
    startButton().disabled = false;
    document.getElementById('goal').focus();
    return;
  }
  // H3: starting a new run discards the previous run's on-page results. Say so once.
  if (undownloadedResults && !startButton().dataset.warned) {
    startButton().dataset.warned = '1';
    showStartError('Starting a new run replaces the current results. '
      + 'Download them or copy what you need first, then press Start again.');
    startButton().disabled = false;
    return;
  }
  startButton().dataset.warned = '';
  let integration_checks = !example && templateSelect.value ? templateChecks : undefined;
  const url = document.getElementById('repo-url').value.trim();
  const repo = url ? {url, commit: document.getElementById('repo-commit').value.trim(),
    paths: document.getElementById('repo-files').value.split(/\r?\n/).map(x => x.trim()).filter(Boolean),
    issue_number: selectedGithubIssue}
    : undefined;
  const checkFile = !example && document.getElementById('integration-checks').files[0];
  if (checkFile) {
    try {
      if (checkFile.size > 256 * 1024) throw new Error();
      integration_checks = JSON.parse(await checkFile.text());
      if (!Array.isArray(integration_checks)) throw new Error();
    } catch {
      showStartError('Choose a valid JSON array of checks, at most 256 KiB.');
      startButton().disabled = false;
      return;
    }
  }
  try {
    const res = await fetch('/start', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({goal: example ? '' : goal, autonomous, workflow: 'feature-crews', example,
                            integration_checks, repo})});
    const body = await res.json();
    if (!body.ok) {
      showStartError(body.error || 'A run is already in progress.');
      startButton().disabled = false;
      return;
    }
  } catch {
    showStartError('Could not reach the server. Check that it is running, then try again.');
    startButton().disabled = false;
    return;
  }
  document.getElementById('start-error').hidden = true;
  resetRunView();
  openCurrentRun();
  poll();
}

async function answer(value) {
  if (answering || pendingId === null) return;
  answering = true;
  document.querySelectorAll('#gatebar-buttons button').forEach(b => b.disabled = true);
  await fetch('/answer', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value, prompt_id: pendingId, run_id: runId})});
  answering = false;
}

async function stopRun() {
  if (!runId) return;
  // Irreversible, and its text is easy to hit by accident: confirm inline first.
  const button = document.getElementById('stop-btn');
  if (button.dataset.confirming) {
    button.dataset.confirming = '';
    button.textContent = 'Stop run';
    await fetch('/stop', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: runId})});
    return;
  }
  button.dataset.confirming = '1';
  button.textContent = 'Confirm: end this run?';
  setTimeout(() => {
    if (button.dataset.confirming) {
      button.dataset.confirming = '';
      button.textContent = 'Stop run';
    }
  }, 6000);
}

function outcomeCopy(state) {
  if (state.outcome === 'completed') {
    return state.workflow === 'feature-crews'
      ? (state.verification === 'PASS' ? 'Feature crews completed. Integration QA passed.'
                                       : 'Draft only. No independent integration checks ran.')
      : (state.verification === 'PASS' ? 'Completed. Planned acceptance checks passed.'
                                       : 'Workflow finished. Acceptance checks not run; download is a draft.');
  }
  if (state.outcome === 'waiting') return 'Waiting for your decision. Independent work is saved. Open the Decision inbox.';
  if (state.outcome === 'rejected') return 'You rejected at an approval gate. Nothing ran after it.';
  if (state.outcome === 'stopped') return 'Stopped. Completed outputs were kept; nothing was rolled back.';
  if (state.outcome === 'failed') {
    if (state.workflow === 'feature-crews' && state.verification) {
      return state.verification === 'NOT_RUN'
        ? 'Integration QA could not run. See the evidence.'
        : 'Integration QA did not pass. See the evidence.';
    }
    return 'Did not complete. See the activity log or retry in Previous projects.';
  }
  return 'Run ended.';
}

function renderRunHeader(state) {
  const header = document.getElementById('run-header');
  header.hidden = !state.run_id;
  if (!state.run_id) return;
  document.getElementById('run-header-workflow').textContent =
    state.workflow === 'feature-crews' ? 'Feature crews' : 'Sequential release';
  document.getElementById('run-header-badge').hidden = !state.autonomous;
  const brief = ((state.example_title || state.goal_excerpt) || '').trim();
  document.getElementById('run-header-brief').textContent = brief ? 'Brief: ' + brief : '';
  document.getElementById('run-header-view-brief').href = projectBriefURL(state.run_id);
  const bits = [];
  if (state.keep_retrying) bits.push('Auto-retry on');
  if (state.output_dir) bits.push('Outputs: ' + state.output_dir);
  if (state.example_title) bits.push('Bundled example');
  if (state.resumed) bits.push('Resumed under the same run ID');
  if (state.verification_scope) bits.push('Verification scope: ' + state.verification_scope);
  if (state.elapsed_seconds != null) {
    const total = Math.floor(state.elapsed_seconds);
    bits.push('Elapsed: ' + Math.floor(total / 60) + 'm ' + (total % 60) + 's');
  }
  document.getElementById('run-header-meta').textContent = bits.join(' \u00b7 ');
}

function renderRunBar(state) {
  runId = state.run_id;
  renderRunHeader(state);
  document.getElementById('runbar').style.display = runId ? 'flex' : 'none';
  document.getElementById('no-active-run').hidden = Boolean(runId);
  document.getElementById('run-nav-dot').hidden = state.done;
  document.getElementById('start-run-hint').textContent = state.done
    ? 'You can stop a run at any time.' : 'Another project is running. You can draft your brief here.';
  document.getElementById('run-inbox-link').hidden = state.outcome !== 'waiting';
  const download = document.getElementById('download-project');
  download.hidden = !state.download_url;
  if (state.download_url) {
    download.href = state.download_url;
    download.textContent = state.verification === 'PASS'
      ? 'Download project (QA passed)'
      : (state.verification === 'CHANGES_REQUIRED' ? 'Download draft (QA did not pass)'
                                                   : 'Download draft (QA not run)');
    download.onclick = () => { downloadedRunIds.add(state.run_id); };
    // Retained downloads remain in history; warn only for unretained results.
    undownloadedResults = !state.artifact_saved && !downloadedRunIds.has(state.run_id);
  } else {
    download.removeAttribute('href');
    // H3: a finished release run without a folder keeps its stage documents
    // only on this page; flag it so Start and Retry can warn first.
    undownloadedResults = state.done && !state.output_dir
      && (state.workflow === 'release' ? state.outcome === 'completed' : Boolean(state.verification));
  }
  const button = document.getElementById('stop-btn');
  button.style.display = state.done && state.outcome !== 'waiting' ? 'none' : '';
  button.disabled = state.stopping;
  document.getElementById('run-status').textContent = state.done
    ? outcomeCopy(state)
    : (state.stopping ? 'Stopping\u2026 a model call or command already running may finish first; nothing after it starts.'
                      : (state.workflow === 'feature-crews' ? 'Running feature crews.' : 'Running.'));
}

function gateTitle(kind, stage, promptText) {
  if (kind === 'retry') return 'Recovery decision: a step failed';
  // Name the artifact, not the agent: release prompts say "Approve this plan?" etc.
  const match = /approve these? ([a-z ]+?)\?/i.exec(promptText || '');
  const artifact = match ? match[1].trim() : (stage ? stage + ' output' : 'this artifact');
  return 'Review the ' + artifact + ' before approving';
}

function renderGateButtons(kind) {
  const buttons = kind === 'retry'
    ? [['r', 'Retry this step'], ['a', 'Retry automatically for this run'], ['s', 'End run']]
    : [['y', 'Approve and continue'], ['n', 'Reject and end run']];
  const container = document.getElementById('gatebar-buttons');
  container.replaceChildren();
  for (const [value, label] of buttons) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.onclick = () => { restoreGateFocus(); answer(value); };
    container.appendChild(b);
  }
  return buttons;
}

function restoreGateFocus() {
  const status = document.getElementById('run-status');
  if (gateOpener && document.contains(gateOpener) && !gateOpener.closest('[hidden]')
      && typeof gateOpener.focus === 'function') {
    gateOpener.focus({preventScroll: true});
  } else if (status && workspaceView === 'current-run') {
    status.focus?.({preventScroll: true});
  }
  gateOpener = null;
}

function renderGate(state) {
  const bar = document.getElementById('gatebar');
  if (state.pending_prompt) {
    if (pendingId !== state.pending_id) {
      pendingId = state.pending_id;
      const kind = state.pending_kind || (state.pending_prompt.includes('[r] Retry') ? 'retry' : 'approval');
      const title = document.getElementById('gatebar-title');
      const view = document.getElementById('gatebar-view');
      gateOpener = document.activeElement;
      title.textContent = gateTitle(kind, state.pending_stage, state.pending_prompt);
      title.hidden = false;
      // The raw CLI prompt stays for parity; the title above carries the meaning.
      document.getElementById('gatebar-text').textContent = state.pending_prompt;
      const buttons = renderGateButtons(kind);
      bar.classList.toggle('stop', kind === 'retry');
      bar.style.display = 'block';
      document.title = '(!) Approval needed';
      // H1: show the artifact this gate decides on, even if follow is off.
      const gateAttempt = state.pending_stage_id ?? [...stages].reverse().find(s => s.name === state.pending_stage)?.attempt_id;
      if (gateAttempt !== undefined && gateAttempt !== null && stages.some(s => s.attempt_id === gateAttempt)) {
        selected = gateAttempt;
        renderList();
        renderDetail();
        view.textContent = 'View artifact';
        view.hidden = false;
        view.onclick = () => {
          openCurrentRun();
          showRunView('timeline');
          selected = gateAttempt;
          following = false;
          document.getElementById('follow-checkbox').checked = false;
          renderList();
          renderDetail();
          document.getElementById('detail-output').focus();
        };
      } else {
        view.hidden = true;
      }
      // H2: never park focus on Approve/Retry; the title (non-committing) gets it.
      if (workspaceView === "current-run") title.focus();
    }
  } else {
    if (pendingId !== null && bar.contains(document.activeElement)) restoreGateFocus();
    pendingId = null;
    bar.style.display = 'none';
    document.title = 'Agentic Dev Team Lab';
  }
}

function statusGlyph(status) {
  return {deferred: '\u2013', pending: '\u25cb', running: '\u25cf', done: '\u2713', failed: '\u2717'}[status] || '\u25cb';
}

function ensureRows(attemptIds) {
  document.getElementById('run-results').hidden = attemptIds.length === 0;
  const list = document.getElementById('agent-list');
  if (list.children.length === attemptIds.length && attemptIds.every((id, index) =>
    list.children[index].firstElementChild?.dataset.attemptId === String(id))) return;
  list.innerHTML = '';
  for (const id of attemptIds) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.className = 'agent-row';
    btn.dataset.attemptId = String(id);
    btn.innerHTML = '<span><span class="dot"></span><span class="task-label"><span class="name"></span>'
      + '<span class="task-assignee" hidden></span></span></span><span class="status"></span>';
    btn.onclick = () => selectStage(id, true);
    li.appendChild(btn);
    list.appendChild(li);
  }
}

// Scroll the timeline only; scrollIntoView would also move the page.
function revealTimelineRow(row) {
  if (!row) return;
  const list = document.getElementById('agent-list');
  const top = list.getBoundingClientRect().top + list.clientTop;
  const bounds = row.getBoundingClientRect();
  if (bounds.top < top) list.scrollTop += bounds.top - top;
  else if (bounds.bottom > top + list.clientHeight) {
    list.scrollTop += bounds.bottom - top - list.clientHeight;
  }
}

// Attached once: the rows are rebuilt when the team grows, the list isn't.
document.getElementById('agent-list').addEventListener('keydown', (e) => {
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  const rows = Array.from(e.currentTarget.querySelectorAll('.agent-row:not(:disabled)'));
  if (!rows.length) return;
  e.preventDefault();
  const idx = rows.indexOf(document.activeElement);
  const next = e.key === 'ArrowDown' ? Math.min(idx + 1, rows.length - 1) : Math.max(idx - 1, 0);
  rows[next].focus({preventScroll: true});
  revealTimelineRow(rows[next]);
});

function showAssignee(element, stage) {
  const agent = stage?.agent;
  element.textContent = agent ? (agent.name && agent.name !== agent.role
    ? agent.name + ' · ' + agent.role : agent.role)
    : stage?.executor === 'orchestrator' ? 'Orchestrator' : '';
  element.hidden = !element.textContent;
}

function stageStatus(stage) {
  if (stage.impact === 'superseded') return 'Failed · superseded';
  if (stage.status === 'waiting') return 'Needs decision';
  if (stage.status === 'deferred') return 'Deferred · not run';
  if (stage.status === 'not_run') return 'Not run';
  if (stage.executor === 'orchestrator' && /^Integration QA(?: retest(?: [0-9]+)?)?$/.test(stage.name)
      && stage.status === 'done') return 'Passed';
  return stage.status;
}

function renderList() {
  const rows = document.getElementById('agent-list').children;
  for (const [index, stage] of stages.entries()) {
    const row = rows[index]?.firstElementChild;
    if (!row) continue;
    showAssignee(row.querySelector('.task-assignee'), stage);
    row.querySelector('.name').textContent = stage.name;
    row.querySelector('.dot').textContent = statusGlyph(stage.status);
    row.querySelector('.status').textContent = stageStatus(stage);
    const presentation = stage.impact === 'superseded' ? 'superseded' : stage.status;
    row.className = 'agent-row status-' + presentation + (stage.attempt_id === selected ? ' selected' : '');
    row.disabled = stage.status === 'pending';
    row.setAttribute('aria-current', stage.attempt_id === selected ? 'true' : 'false');
  }
}

function selectStage(attemptId, manual) {
  selected = attemptId;
  if (manual) {
    following = false;
    document.getElementById('follow-checkbox').checked = false;
  }
  renderList();
  renderDetail();
}

function renderDetail() {
  const stage = stages.find(s => s.attempt_id === selected);
  document.getElementById('detail-title').textContent =
    stage ? `${stage.name} · ${stageStatus(stage)}` : 'Select a task';
  showAssignee(document.getElementById('detail-assignee'), stage);
  const hasOutput = stage && stage.output !== null && stage.output !== undefined;
  document.getElementById('copy-btn').style.display = hasOutput ? 'inline-block' : 'none';
  const raw = hasOutput ? stage.output : '(no output yet)';
  if (lastRenderedKey === selected && lastRenderedOutput === raw) return;
  lastRenderedKey = selected;
  lastRenderedOutput = raw;
  const panel = document.getElementById('detail-output');
  // stage.html is built and escaped by the server (team_agents/markdown.py).
  if (hasOutput) panel.innerHTML = stage.html; else panel.textContent = raw;
}

function autoFollow() {
  if (!following) return;
  const runningStage = stages.find(s => s.status === 'running');
  const target = runningStage
    ? runningStage.attempt_id
    : [...stages].reverse().find(s => s.status !== 'pending')?.attempt_id;
  if (target && target !== selected) {
    selected = target;
    renderList();
    renderDetail();
    revealTimelineRow(document.querySelector('#agent-list .agent-row.selected'));
  }
}

function appendLog(newLines) {
  if (!newLines.length) return;
  const pre = document.getElementById('log');
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
  pre.textContent += (pre.textContent ? '\n' : '') + newLines.join('\n');
  document.getElementById('log-summary').textContent = 'Activity log \u2014 ' + newLines[newLines.length - 1];
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

document.getElementById('copy-btn').onclick = () => {
  navigator.clipboard.writeText(document.getElementById('detail-output').innerText);
};
document.getElementById('follow-checkbox').onchange = (e) => {
  following = e.target.checked;
  if (following) autoFollow();
};

let displayedSegment;
let pollTimer;
async function poll() {
  clearTimeout(pollTimer);
  const previousRunId = runId;  // renderRunBar rewrites runId from the fresh state
  let state;
  try {
    const res = await fetch('/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    state = await res.json();
  } catch {
    // H4: one failed poll must never freeze the page on "Running."
    pollFailures += 1;
    if (pollFailures >= 3) {
      document.getElementById('run-status').textContent =
        'Lost connection to the server. Retrying\u2026 the run keeps going without this page.';
    }
    pollTimer = setTimeout(poll, Math.min(1000 * pollFailures, 10000));
    return;
  }
  pollFailures = 0;
  if (displayedSegment !== state.segment_id) {
    if (displayedSegment) resetRunView();
    displayedSegment = state.segment_id;
  }
  stages = state.stages.map((stage, index) => ({...stage, attempt_id: stage.attempt_id ?? index + 1}));
  ensureRows(stages.map(s => s.attempt_id));
  renderList();
  autoFollow();
  renderDetail();
  if (state.log.length > lastLogLength) {
    appendLog(state.log.slice(lastLogLength));
    lastLogLength = state.log.length;
  }
  renderGate(state);
  renderRunBar(state);
  renderWorkboard(state.workboard || []);
  if (!state.done) {
    startButton().disabled = true;
    pollTimer = setTimeout(poll, 1000);
  }
  else {
    if (!state.run_id && previousRunId) {
      // The run we were watching is gone from memory: the server restarted.
      document.getElementById('run-status').textContent =
        'This run is no longer available (the server restarted). An interrupted feature-crew run '
        + 'can be resumed from Previous projects.';
    }
    startButton().disabled = false;
    if (workspaceView === 'history') loadHistory();
    if (state.outcome === 'waiting') pollTimer = setTimeout(poll, 2500);
  }
}

function renderWorkboard(items) {
  const list = document.getElementById('workboard-list');
  document.getElementById('workboard-empty').hidden = Boolean(items.length);
  document.getElementById('workboard-count').textContent = items.length ? '(' + items.length + ')' : '';
  list.replaceChildren();
  for (const item of items) {
    const row = document.createElement('li');
    const title = document.createElement('strong');
    title.textContent = (item.kind === 'check' ? 'Check ' : 'Request ') + item.id;
    const parties = document.createElement('div');
    parties.textContent = (item.kind === 'check' ? 'Host: ' : 'Requester: ') + item.requester
      + ' \u2192 Owner: ' + item.owner + ' \u00b7 ' + item.text;
    const lifecycle = document.createElement('div');
    lifecycle.textContent = 'Lifecycle: ' + item.lifecycle
      .map(step => step.status + ' (' + step.revision + ')').join(' \u2192 ');
    row.append(title, parties, lifecycle);
    if (item.owner_task && item.verify_task) {
      const tasks = document.createElement('div');
      tasks.textContent = 'Work: ' + item.owner_task + ' · Verification: ' + item.verify_task;
      row.append(tasks);
    }
    list.appendChild(row);
  }
}

function resetRunView() {
  renderWorkboard([]);
  stages = [];
  selected = null;
  pendingId = null;
  lastLogLength = 0;
  lastRenderedKey = null;
  lastRenderedOutput = null;
  undownloadedResults = false;
  document.getElementById('agent-list').replaceChildren();
  document.getElementById('run-results').hidden = true;
  showRunView('timeline');
  document.getElementById('log').textContent = '';
}

function projectBriefURL(id) {
  return '/runs/' + encodeURIComponent(id) + '/brief';
}

async function loadHistory() {
  const list = document.getElementById('history-list');
  try {
    const response = await fetch('/history', {cache: 'no-store'});
    if (!response.ok) throw new Error('History unavailable');
    const {projects} = await response.json();
    list.replaceChildren();
    if (!projects.length) {
      const item = document.createElement('li');
      item.textContent = 'No saved projects yet.';
      list.appendChild(item);
    }
    for (const project of projects) {
      const item = document.createElement('li');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = 'Run again';
      retry.disabled = project.status === 'running' || project.status === 'started';
      retry.onclick = () => retryProject(project, retry);
      const name = project.brief.trim().replace(/\s+/g, ' ');
      // Settings badges: what a retry would reuse, visible before it spends money.
      const badges = [project.workflow === 'feature-crews' ? 'Feature crews' : 'Release'];
      if (project.autonomous) badges.push('Autonomous');
      if (project.auto_retry) badges.push('Auto-retry');
      if (project.example) badges.push('Example: ' + project.example);
      if (project.output_root) badges.push('Outputs: ' + project.output_root);
      const title = document.createElement('strong');
      title.className = 'history-title';
      title.textContent = name.length > 110 ? name.slice(0, 110) + '…' : name;
      const description = document.createElement('p');
      description.className = 'workspace-meta';
      description.textContent = [project.status === 'waiting' ? 'Waiting for your decision' : project.status,
        ...badges, new Date(project.created_at).toLocaleString()].join(' · ');
      const actions = document.createElement('div');
      actions.className = 'history-actions';
      item.append(title, description, actions);
      if (project.status === 'waiting') {
        const viewInbox = document.createElement('a');
        viewInbox.href = '#decisions';
        viewInbox.textContent = 'Open Decision inbox';
        actions.append(viewInbox);
      } else {
        actions.append(retry);
      }
      if (project.recoverable) {
        const recover = document.createElement('button');
        recover.type = 'button';
        recover.textContent = 'Recover from saved work';
        recover.title = 'Create a linked run using matching saved replies. The original stays unchanged.';
        recover.onclick = () => retryProject(project, recover, true);
        actions.append(recover);
      }
      if (project.resumable) {
        const resume = document.createElement('button');
        resume.type = 'button';
        resume.textContent = 'Resume';
        resume.title = 'Continue this run under the same run ID. Completed steps are '
          + 'reused; unfinished steps and all integration QA run again.';
        resume.onclick = () => resumeProject(project, resume);
        actions.append(resume);
        const resumeWithDecision = document.createElement('button');
        resumeWithDecision.type = 'button';
        resumeWithDecision.textContent = 'Resume with decision';
        resumeWithDecision.title = 'Give reconciliation one implementation decision for this attempt.';
        resumeWithDecision.onclick = () => {
          const decision = window.prompt('Decision for this attempt (keep the original scope and checks):');
          if (decision?.trim()) resumeProject(project, resumeWithDecision, decision.trim());
        };
        actions.append(resumeWithDecision);
      }
      const viewBrief = document.createElement('a');
      viewBrief.href = projectBriefURL(project.id);
      viewBrief.target = '_blank';
      viewBrief.rel = 'noopener';
      viewBrief.textContent = 'View brief (new tab)';
      actions.append(viewBrief);
      if (project.workflow === 'feature-crews') {
        const saveTemplate = document.createElement('button');
        saveTemplate.type = 'button';
        saveTemplate.textContent = 'Save as template';
        saveTemplate.onclick = async () => {
          const name = window.prompt('Template name');
          if (!name?.trim()) return;
          const feedback = document.getElementById('history-feedback');
          try {
            const response = await fetch('/templates', {method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({run_id: project.id, name: name.trim()})});
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'Could not save the template.');
            feedback.textContent = 'Template saved. Choose it in New project.';
            refreshTemplates();
          } catch (error) {
            feedback.textContent = error.message;
          }
        };
        actions.append(saveTemplate);
        const viewHandoffs = document.createElement('a');
        viewHandoffs.href = '/runs/' + encodeURIComponent(project.id) + '/handoffs';
        viewHandoffs.target = '_blank';
        viewHandoffs.rel = 'noopener';
        viewHandoffs.textContent = 'View crew handoffs (new tab)';
        actions.append(viewHandoffs);
      }
      if (project.patch_url) {
        const patch = document.createElement('a');
        patch.href = project.patch_url;
        patch.textContent = 'Download draft patch';
        actions.append(patch);
      }
      if (project.download_url) {
        const download = document.createElement('a');
        download.href = project.download_url;
        download.textContent = project.verification === 'PASS' ? ' Download (checks passed)' : ' Download draft';
        download.title = project.verification_scope || 'See verification.json for the checks and scope.';
        actions.append(download);
      }
      list.appendChild(item);
    }
  } catch {
    list.textContent = 'Could not load local project history.';
  }
}

async function retryProject(project, button, recover = false) {
  const label = recover ? 'Recover from saved work' : 'Run again';
  // A retry spends money with the old settings, so confirm with them shown
  // first; the second click starts it (keeping the link to this project).
  if (!button.dataset.confirming) {
    const resultsAtRisk = undownloadedResults
      ? ' This replaces the current results; download them first if you want them.'
      : '';
    button.textContent = (recover
      ? 'Confirm: each recovery can use up to the original run’s remaining model calls.'
      : 'Confirm: start a new run with these settings?') + resultsAtRisk;
    button.dataset.confirming = '1';
    setTimeout(() => {
      if (button.dataset.confirming) {
        button.dataset.confirming = '';
        button.textContent = label;
      }
    }, 8000);
    return;
  }
  button.dataset.confirming = '';
  button.textContent = label;
  button.disabled = true;
  try {
    const response = await fetch(recover ? '/recover' : '/retry', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: project.id})});
    const body = await response.json();
    if (!body.ok) throw new Error(body.error || (recover ? 'Could not recover this project.' : 'Could not retry this project.'));
    resetRunView();
    openCurrentRun();
    poll();
  } catch (error) {
    button.disabled = false;
    document.getElementById('history-feedback').textContent = error.message;
  }
}

async function resumeProject(project, button, reconciliationNote = "") {
  button.disabled = true;
  try {
    const response = await fetch('/resume', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: project.id, reconciliation_note: reconciliationNote})});
    const body = await response.json();
    if (!body.ok) throw new Error(body.error || 'Could not resume this project.');
    resetRunView();
    openCurrentRun();
    poll();
  } catch (error) {
    button.disabled = false;
    document.getElementById('history-feedback').textContent = error.message;
  }
}

async function attachIfRunning(attempt = 0) {
  let state;
  try {
    const res = await fetch('/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    state = await res.json();
  } catch {
    if (attempt < 5) setTimeout(() => attachIfRunning(attempt + 1), 1000 * (attempt + 1));
    return;
  }
  if (state.run_id) {
    if (!location.hash && (!state.done || state.outcome === 'waiting')
        && !document.getElementById('start').contains(document.activeElement)) {
      showWorkspace('current-run');
    }
    poll();
  }
}

let inboxSnapshot = '';
function adviserControls(question, answer) {
  const panel = document.createElement('div');
  panel.className = 'decision-adviser';
  const suggest = document.createElement('button');
  suggest.type = 'button';
  suggest.textContent = 'Ask adviser';
  suggest.title = 'Draft a reply you can edit. Nothing is submitted.';
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  const preview = document.createElement('div');
  preview.hidden = true;
  const reason = document.createElement('p');
  const choice = document.createElement('p');
  const draft = document.createElement('pre');
  const use = document.createElement('button');
  use.type = 'button';
  use.textContent = 'Use draft';
  use.onclick = () => {
    if (answer.value.trim() && !window.confirm('Replace the text you entered with this draft?')) return;
    answer.value = draft.textContent;
    answer.focus();
  };
  preview.append(reason, choice, draft, use);
  panel.append(suggest, status, preview);
  suggest.onclick = async () => {
    suggest.disabled = true;
    status.textContent = 'Adviser is drafting…';
    try {
      const response = await fetch('/decisions/suggest', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({run_id: question.run_id, question_id: question.id})});
      const result = await response.json();
      if (!result.ok) throw new Error(result.error || 'Could not draft a reply.');
      reason.textContent = result.advice.label + ': ' + result.advice.reason;
      choice.hidden = !result.advice.owner_choice;
      choice.textContent = result.advice.owner_choice ? 'Your choice: ' + result.advice.owner_choice : '';
      draft.textContent = result.advice.draft;
      preview.hidden = false;
      status.textContent = 'Draft only. Review it before sending.';
    } catch (error) {
      status.textContent = error.message;
      suggest.disabled = false;
    }
  };
  return panel;
}

async function updateInbox() {
  try {
    const response = await fetch('/decisions', {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const {questions} = await response.json();
    document.getElementById('decision-count').textContent = questions.length
      ? questions.length + (questions.length === 1 ? ' decision' : ' decisions')
      : 'No pending questions';
    const badge = document.getElementById('inbox-nav-count');
    badge.hidden = !questions.length;
    badge.textContent = String(questions.length);
    badge.setAttribute('aria-label', questions.length + ' pending decisions');
    const signature = JSON.stringify(questions);
    if (signature === inboxSnapshot) return;
    const list = document.getElementById('decision-list');
    // Don't interrupt typing when another crew posts a new question.
    if (list.contains(document.activeElement) && document.activeElement.tagName === 'TEXTAREA') return;
    inboxSnapshot = signature;
    list.replaceChildren();
    for (const q of questions) {
      const form = document.createElement('form');
      form.className = 'decision-question';
      const heading = document.createElement('h3');
      heading.textContent = q.project;
      form.append(heading);
      const blocked = document.createElement('p');
      blocked.textContent = 'Affected crews: ' + q.details.blocked_features.join(', ');
      form.append(blocked);
      const issues = document.createElement('ul');
      for (const [crew, reasons] of Object.entries(q.details.issues)) {
        for (const reason of reasons) {
          const item = document.createElement('li');
          item.textContent = crew + ': ' + reason;
          issues.append(item);
        }
      }
      form.append(issues);
      const button = document.createElement('button');
      let answer;
      if (!q.answered) {
        const label = document.createElement('label');
        label.textContent = 'Your decision';
        answer = document.createElement('textarea');
        answer.required = true;
        answer.maxLength = 4000;
        label.append(answer);
        form.append(label, adviserControls(q, answer));
        button.textContent = 'Send decision';
      } else {
        button.textContent = 'Continue with saved decision';
      }
      form.append(button);
      if (q.can_return) {
        const returnToCrews = document.createElement('button');
        returnToCrews.type = 'button';
        returnToCrews.textContent = 'Return to crews';
        returnToCrews.title = 'Re-review older questions without sending an answer or starting over.';
        returnToCrews.onclick = async () => {
          returnToCrews.disabled = true;
          try {
            const r = await fetch('/decisions/return-to-crews', {method: 'POST',
              headers: {'Content-Type': 'application/json'}, body: JSON.stringify({run_id: q.run_id})});
            const result = await r.json();
            if (!result.ok) throw new Error(result.error || 'Could not re-review the questions.');
            resetRunView();
            openCurrentRun();
            poll();
          } catch (error) {
            returnToCrews.disabled = false;
            document.getElementById('decision-feedback').textContent = error.message;
          }
        };
        form.append(returnToCrews);
      }
      const stop = document.createElement('button');
      stop.type = 'button';
      stop.textContent = 'Stop project';
      stop.onclick = async () => {
        if (!window.confirm('Stop this project? Completed work is kept, but it cannot resume.')) return;
        try {
          const r = await fetch('/stop', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({run_id: q.run_id})});
          if (!r.ok) throw new Error();
          updateInbox();
        } catch {
          document.getElementById('decision-feedback').textContent = 'Could not stop this project.';
        }
      };
      form.append(stop);
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        button.disabled = true;
        const feedback = document.getElementById('decision-feedback');
        try {
          const r = await fetch('/decisions/' + (q.answered ? 'continue' : 'answer'), {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({run_id: q.run_id, question_id: q.id, answer: answer?.value})
          });
          const result = await r.json();
          if (!result.ok) throw new Error(result.error || 'Could not save the decision.');
          feedback.textContent = result.resumed ? 'Decision saved. The run is continuing.'
            : 'Decision saved. Work already in flight can finish. If another project is running, '
              + 'return here to continue once it finishes.';
          answer?.blur();
          inboxSnapshot = '';
          await updateInbox();
          if (result.resumed) poll();
          else attachIfRunning();
        } catch (error) {
          feedback.textContent = error.message;
          button.disabled = false;
        }
      });
      list.append(form);
    }
  } catch {
    document.getElementById('decision-count').textContent = 'Inbox unavailable';
  }
}
showWorkspace(location.hash.slice(1));
attachIfRunning();
if (workspaceView !== 'decisions') updateInbox();
setInterval(updateInbox, 4000);
