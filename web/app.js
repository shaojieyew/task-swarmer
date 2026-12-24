"use strict";

const byId = (id) => document.getElementById(id);
const svgNS = "http://www.w3.org/2000/svg";
const views = { inbox: "Decision inbox", board: "Task board", office: "Swarmer Office", archive: "Archive", guide: "Guide", settings: "Settings" };
const viewAliases = { mcp: "guide" };
const boardPath = "/board";
const states = {
  todo: { title: "TODO", icon: "todo" },
  in_progress: { title: "In progress", icon: "progress" },
  to_review: { title: "To review", icon: "review", hint: "Waiting for me" },
  blocked: { title: "Blocked", icon: "blocked", hint: "Waiting on external" },
  done: { title: "Done", icon: "done" },
};
const priorityRank = { high: 0, normal: 1, low: 2 };
const outcomeLabels = { ready: "Ready to review", question: "Decision needed", error: "Run needs attention", demo: "Sample review" };
const workerLabels = { idle: "Demo worker ready", running: "Demo worker running", paused: "Demo worker paused", error: "Demo worker needs attention" };
let board = null;
let view = "inbox";
let officeRoom = "to_review";
let renderedKey;
let boardRequest = 0;
let archiveRequest = 0;
let archivePage = 1;
let archive = null;
let taskRequest = 0;
let selectedId = null;
let selectedTask = null;
let selectedVersion = null;
let selectedReview = null;
let reviewChanged = false;
let renderedDetail;
let replyVersion = null;
let newParent = null;
let sendingAction = false;
let savingTags = false;
let savingBrief = false;
let changingWorker = false;
let toastTimer;
let searchTimer;
let searchRequest = 0;
let selectedStatus = null;
let selectedNotes = [];
let noteState = null;
let noteDirty = false;
let noteBusy = false;
let noteRequest = 0;
let dragTask = null;
let officeDrag = null;
let moveTask = null;
let moveBusy = false;
let linkTaskId = null;
const BOT_SCALE = 0.78;

function storedPreference(key) {
  try {
    return localStorage.getItem(`task-swarmer.${key}`) ?? localStorage.getItem(`patchroom.${key}`);
  } catch { return null; }
}

function storePreference(key, value) {
  try { localStorage.setItem(`task-swarmer.${key}`, value); } catch { /* Keep this session's setting. */ }
}

function storeFlag(key, value) {
  storePreference(key, value ? "1" : "0");
}

const tagFilter = new Set();
let tagSuggestions = [];
let hideSubtasks = storedPreference("hideSubtasks") === "1";
let showDone = storedPreference("showDone") === "1";
try {
  for (const tag of JSON.parse(storedPreference("tagFilter") || "[]")) {
    if (typeof tag === "string") tagFilter.add(tag);
  }
} catch { /* Start with no tag filter. */ }
const drafts = new Map();
const textEncoder = new TextEncoder();
const linkKinds = { jira: "Jira", mr: "Merge request", confluence: "Confluence" };
const humanActionIds = ["todo", "blocked", "to_review", "done"];
const moveTitles = { todo: "TODO", in_progress: "In progress", to_review: "To review", blocked: "Blocked", done: "Done" };
const fallbackActions = {
  todo: ["blocked", "to_review", "done"],
  in_progress: ["blocked"],
  to_review: ["todo", "blocked", "done"],
  blocked: ["todo", "to_review"],
  done: ["todo"],
};

function elt(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function glyph(name, className = "icon", viewBox) {
  const node = document.createElementNS(svgNS, "svg");
  const use = document.createElementNS(svgNS, "use");
  node.setAttribute("class", className);
  node.setAttribute("aria-hidden", "true");
  if (viewBox) node.setAttribute("viewBox", viewBox);
  use.setAttribute("href", `#${name}`);
  node.append(use);
  return node;
}

function statusIcon(status, solid = false) {
  const name = `i-${states[status].icon}${solid ? "-solid" : ""}`;
  return glyph(name, `icon status-icon status-${status.replaceAll("_", "-")}`);
}

function empty(heading, description) {
  const node = elt("div", "empty-state");
  const text = elt("p");
  text.append(elt("strong", "", heading));
  if (description) text.append(document.createTextNode(description));
  node.append(text);
  return node;
}

function taskButton(task, className, scope) {
  const button = elt("button", className);
  button.type = "button";
  button.dataset.task = task.id;
  button.dataset.focusKey = `${scope}-${task.id}`;
  return button;
}

function replace(container, ...nodes) {
  const active = document.activeElement;
  const key = container.contains(active) ? active.dataset.focusKey : null;
  container.replaceChildren(...nodes);
  if (key) container.querySelector(`[data-focus-key="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
}

function taskRef(task) { return `PR-${String(task.id).padStart(3, "0")}`; }

function tasksAt(status, filtered = false) {
  const priority = filtered ? byId("priority-filter").value : "all";
  return (board?.tasks || [])
    .filter((task) => task.status === status && (priority === "all" || task.priority === priority)
      && (!filtered || !tagFilter.size || task.tags?.length && [...tagFilter].every((tag) => task.tags.includes(tag)))
      && (!filtered || !hideSubtasks || !task.parent_id))
    .sort((a, b) => {
      const rank = priorityRank[a.priority] - priorityRank[b.priority];
      if (rank) return rank;
      return status === "todo" ? a.id - b.id : String(b.updated_at).localeCompare(String(a.updated_at));
    });
}

function summary(task) { return task.review?.summary || task.summary || task.description; }

// Cards show plain text: strip Markdown checkboxes, links, and emphasis markers.
function plainText(value) {
  if (!value) return "";
  return value
    .replace(/\\([\[\]()])/g, "$1")
    .replace(/!\[[^\]]*\]\([^)\s]*\)|\[([^\]]*)\]\([^)\s]*\)/g, "$1")
    .replace(/^[-*+] \[[ x]\] /gm, "")
    .replace(/`{1,3}/g, "")
    .replace(/\*\*|__|==/g, "")
    .replace(/(^|\s)[*_]([^*_]+)[*_](?=\s|$)/g, "$1$2")
    .replace(/~~/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function cardSnippet(task) {
  return plainText(summary(task)).slice(0, 320);
}

// Render task briefs as Markdown with DOM nodes only: no innerHTML anywhere, and
// links are limited to http(s). Task references (PR-039) open the task panel.
function mdInline(text, target) {
  const pattern = /`[^`\n]+`|(?<!!)\[(?<label>[^\]\n]+)\]\((?<url>https?:\/\/[^)\s]+)\)|\*\*[^*\n]+\*\*|~~[^~\n]+~~|(?<![#/\w])PR-[0-9]{1,16}\b|\*[^*\n]+\*|(?<!\w)_[^_\n]+_(?!\w)/g;
  let last = 0;
  for (let match; (match = pattern.exec(text));) {
    if (match.index > last) target.append(text.slice(last, match.index));
    const raw = match[0];
    if (raw.startsWith("`")) {
      target.append(elt("code", "md-code", raw.slice(1, -1)));
    } else if (match.groups.url) {
      const link = elt("a", "md-link", match.groups.label);
      link.href = match.groups.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      target.append(link);
    } else if (raw.startsWith("PR-")) {
      const id = Number(raw.slice(3));
      if (Number.isSafeInteger(id) && id > 0) {
        const link = elt("a", "md-taskref", raw);
        link.href = `${boardPath}#${taskRef({ id })}`;
        link.addEventListener("click", (event) => {
          if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          if (id !== selectedId) openTask(id);
        });
        target.append(link);
      } else {
        target.append(raw);
      }
    } else if (raw.startsWith("**")) {
      target.append(elt("strong", "", raw.slice(2, -2)));
    } else if (raw.startsWith("~~")) {
      target.append(elt("del", "", raw.slice(2, -2)));
    } else {
      target.append(elt("em", "", raw.slice(1, -1)));
    }
    last = pattern.lastIndex;
  }
  if (last < text.length) target.append(text.slice(last));
}

function mdRow(line) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map((cell) => cell.replace(/\\\|/g, "|").trim());
}

function mdTableAligns(line) {
  const cells = mdRow(line);
  if (!cells.length || !cells.every((cell) => /^:?-+:?$/.test(cell) && cell.includes("-"))) return null;
  return cells.map((cell) => (cell.startsWith(":") && cell.endsWith(":") ? "center" : cell.endsWith(":") ? "right" : cell.startsWith(":") ? "left" : ""));
}

function mdTableStart(lines, index) {
  const line = lines[index];
  if (!line || !line.includes("|") || index + 1 >= lines.length) return null;
  const aligns = mdTableAligns(lines[index + 1]);
  if (!aligns || aligns.length !== mdRow(line).length) return null;
  return aligns;
}

function renderMarkdown(value) {
  const container = elt("div", "detail-copy brief-md");
  const lines = String(value).replace(/\r\n?/g, "\n").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (line.startsWith("```")) {
      const body = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) { body.push(lines[i]); i++; }
      i++;
      const pre = document.createElement("pre");
      pre.append(elt("code", "md-code", body.join("\n")));
      container.append(pre);
      continue;
    }
    const heading = /^#{1,4}\s+(.*)$/.exec(line);
    if (heading) {
      const p = elt("p", "md-heading");
      mdInline(heading[1], p);
      container.append(p);
      i++;
      continue;
    }
    const orderedItem = /^([0-9]{1,3})[.)]\s+(.*)$/.exec(line);
    const bulletItem = orderedItem ? null : /^[-*+]\s+(.*)$/.exec(line);
    if (orderedItem || bulletItem) {
      const list = document.createElement(orderedItem ? "ol" : "ul");
      if (orderedItem) list.start = Number(orderedItem[1]);
      while (i < lines.length) {
        const item = (orderedItem ? /^([0-9]{1,3})[.)]\s+(.*)$/ : /^[-*+]\s+(.*)$/).exec(lines[i]);
        if (!item) break;
        const li = document.createElement("li");
        let body = orderedItem ? item[2] : item[1];
        const check = /^\[( |x|X)\]\s+/.exec(body);
        if (check) {
          li.append(check[1] === " " ? "☐ " : "☑ ");
          body = body.slice(check[0].length);
        }
        mdInline(body, li);
        list.append(li);
        i++;
      }
      container.append(list);
      continue;
    }
    const quote = /^>\s?(.*)$/.exec(line);
    if (quote) {
      const p = elt("p", "md-quote");
      mdInline(quote[1], p);
      container.append(p);
      i++;
      continue;
    }
    const aligns = mdTableStart(lines, i);
    if (aligns) {
      const wrap = elt("div", "md-table-wrap");
      const table = document.createElement("table");
      const head = document.createElement("thead");
      const headRow = document.createElement("tr");
      mdRow(line).forEach((cell, index) => {
        const th = elt("th");
        th.scope = "col";
        if (aligns[index]) th.style.textAlign = aligns[index];
        mdInline(cell, th);
        headRow.append(th);
      });
      head.append(headRow);
      table.append(head);
      const body = document.createElement("tbody");
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes("|") && !/^(#{1,4}\s|[-*+]\s|[0-9]{1,3}[.)]\s|>|```)/.test(lines[i])) {
        const row = document.createElement("tr");
        const cells = mdRow(lines[i]);
        for (let index = 0; index < aligns.length; index++) {
          const td = elt("td");
          if (aligns[index]) td.style.textAlign = aligns[index];
          mdInline(cells[index] || "", td);
          row.append(td);
        }
        body.append(row);
        i++;
      }
      table.append(body);
      wrap.append(table);
      container.append(wrap);
      continue;
    }
    const paragraph = [line];
    i++;
    while (i < lines.length && lines[i].trim()
      && !/^(#{1,4}\s|[-*+]\s|[0-9]{1,3}[.)]\s|>|```)/.test(lines[i])
      && !mdTableStart(lines, i)) {
      paragraph.push(lines[i]);
      i++;
    }
    const p = document.createElement("p");
    paragraph.forEach((part, index) => {
      if (index) p.append(document.createElement("br"));
      mdInline(part, p);
    });
    container.append(p);
  }
  return container;
}

// Blocked tasks carry a *Pending: …* / *Blocked: …* sentence in their brief.
function waitingReason(task) {
  const match = /\*\s*((?:blocked|pending|on hold|waiting)\b[^*]{4,240}?)\s*(?:\.\s*)?\*/i.exec(task.description || "");
  if (!match) return null;
  const reason = plainText(match[1]);
  if (/^(?:on hold|waiting)\b/i.test(reason)) return reason;
  return `Waiting: ${reason.replace(/^(?:blocked|pending)\s*:\s*/i, "").trim() || "on external"}`;
}

function reviewCard(task, scope) {
  const card = taskButton(task, "review-card", scope);
  const marker = elt("span", "review-card-icon");
  marker.append(statusIcon(task.status));
  const content = elt("span", "review-card-content");
  const snippet = task.review?.decision || cardSnippet(task);
  content.append(elt("span", "review-card-title", task.title));
  if (snippet) content.append(elt("span", "review-card-summary", snippet));
  const end = elt("span", "review-card-end");
  const tag = task.review ? outcomeLabels[task.review.outcome] : null;
  if (tag) end.append(elt("span", "pill review-pill", tag));
  end.append(glyph("i-arrow"));
  card.append(marker, content, end);
  return card;
}

function renderInbox() {
  const reviews = tasksAt("to_review");
  byId("review-count").textContent = `${reviews.length} waiting`;
  replace(byId("review-list"), ...(reviews.length ? reviews.map((task) => reviewCard(task, "inbox")) : [empty("You are caught up.", "Agent questions and ready work will appear here.")]));
  const tiles = Object.entries(states).map(([status, state]) => {
    const tile = elt("a", "flow-tile");
    tile.href = `#board/${status}`;
    tile.dataset.focusKey = `flow-${status}`;
    const label = elt("span", "flow-tile-label");
    label.append(statusIcon(status), document.createTextNode(state.title));
    tile.append(label, elt("strong", "", tasksAt(status).length));
    return tile;
  });
  replace(byId("flow-list"), ...tiles);
}

function taskTags(task, limit = 3) {
  return (task.tags || []).slice(0, limit).map((tag) => elt("span", "pill tag-pill", tag));
}

function parentChip(task) {
  const parent = board.tasks.find((item) => item.id === task.parent_id);
  const chip = elt("span", "pill parent-pill", `↳ ${taskRef({ id: task.parent_id })}`);
  if (parent) chip.title = parent.title;
  return chip;
}

function subtaskProgress(task) {
  // The server counts every direct child, including ones already archived.
  if (!task.subtask_count) return null;
  return `${task.subtasks_done ?? 0}/${task.subtask_count}`;
}

function boardCard(task, claimed) {
  const card = taskButton(task, "board-card", "board");
  card.draggable = true;
  const ref = taskRef(task);
  card.append(elt("span", "board-card-ref", ref), elt("span", "board-card-title", task.title));
  if (task.parent_id) card.append(parentChip(task));
  const snippet = cardSnippet(task);
  if (snippet) card.append(elt("span", "board-card-summary", snippet));
  const waiting = task.status === "blocked" ? waitingReason(task) : null;
  if (waiting) {
    const wait = elt("span", "board-card-wait", waiting);
    wait.prepend(glyph("i-clock"));
    card.append(wait);
  }
  const foot = elt("span", "board-card-footer");
  if (claimed) {
    const badge = elt("span", "pill claim-pill", "Claimed");
    badge.title = "Recorded agent claim. This does not indicate live activity.";
    foot.append(badge);
  }
  if (task.priority !== "normal") foot.append(elt("span", `pill ${task.priority}`, `${task.priority === "high" ? "High" : "Low"} priority`));
  foot.append(...taskTags(task));
  const progress = subtaskProgress(task);
  for (const [icon, count, label] of [["note", task.comment_count, "comments"]]) {
    if (!count) continue;
    const item = elt("span");
    item.setAttribute("aria-label", `${count} ${label}`);
    item.append(glyph(`i-${icon}`), document.createTextNode(count));
    foot.append(item);
  }
  if (progress) {
    const item = elt("span");
    item.setAttribute("aria-label", `${progress} subtasks done`);
    item.title = "Subtask progress";
    item.append(glyph("i-subtask"), document.createTextNode(progress));
    foot.append(item);
  }
  if (foot.childElementCount) card.append(foot);
  const wrap = elt("div", "board-card-wrap");
  const copy = elt("button", "board-card-copy");
  copy.type = "button";
  copy.dataset.focusKey = `copy-link-${task.id}`;
  setCopyTaskLink(copy, ref);
  copy.append(glyph("i-copy"));
  wrap.append(card, copy);
  return wrap;
}

function tagCounts() {
  const counts = new Map();
  for (const task of board.tasks) for (const tag of task.tags || []) counts.set(tag, (counts.get(tag) || 0) + 1);
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

function renderTagFilter() {
  const container = byId("board-tag-filter");
  const tags = tagCounts();
  container.hidden = !tags.length && !tagFilter.size;
  if (container.hidden) return;
  const chips = tags.map(([tag, count]) => {
    const chip = elt("button", `tag-chip${tagFilter.has(tag) ? " is-on" : ""}`, tag);
    chip.type = "button";
    chip.dataset.tagFilter = tag;
    chip.setAttribute("aria-pressed", String(tagFilter.has(tag)));
    chip.append(elt("span", "tag-chip-count", String(count)));
    return chip;
  });
  if (tagFilter.size) {
    const clear = elt("button", "tag-chip tag-chip-clear", "Clear");
    clear.type = "button";
    clear.dataset.tagClear = "";
    chips.unshift(clear);
  }
  replace(container, ...chips);
}

function setTagFilter(tag, on) {
  if (on) tagFilter.add(tag);
  else tagFilter.delete(tag);
  storePreference("tagFilter", JSON.stringify([...tagFilter]));
  render(true);
}

function renderBoard() {
  if (dragTask) return;
  // The task list and queue are read separately. Only mark a claim for the same version.
  const claims = new Map((board.work_state?.in_progress || [])
    .filter((task) => task.external_claim)
    .map((task) => [task.id, task.version]));
  const columns = Object.entries(states)
    .filter(([status]) => status !== "done" || showDone)
    .map(([status, state]) => {
      const items = tasksAt(status, true);
      const column = elt("section", "board-column");
      column.id = `column-${status}`;
      const heading = elt("h2", "board-column-heading");
      heading.id = `heading-${status}`;
      heading.append(statusIcon(status), document.createTextNode(state.title));
      if (state.hint) heading.append(elt("span", "board-column-hint", state.hint));
      if (status === "done") {
        const collapse = elt("button", "board-column-hide", "Hide");
        collapse.type = "button";
        collapse.dataset.doneToggle = "";
        collapse.title = "Hide the Done column";
        heading.append(collapse);
      }
      heading.append(elt("small", "", items.length));
      const list = elt("div", "board-column-content");
      const cards = items.map((task) => boardCard(task, status === "in_progress" && claims.get(task.id) === task.version));
      list.append(...(cards.length ? cards : [elt("p", "column-empty", "No matching tasks")]));
      column.setAttribute("aria-labelledby", heading.id);
      column.append(heading, list);
      return column;
    });
  replace(byId("board-columns"), ...columns);
  renderTagFilter();
  const doneToggle = byId("done-toggle");
  doneToggle.hidden = showDone;
  doneToggle.textContent = `Show done · ${tasksAt("done", true).length}`;
  doneToggle.setAttribute("aria-pressed", "false");
  const subtaskToggle = byId("subtask-toggle");
  subtaskToggle.textContent = hideSubtasks ? "Show subtasks" : "Hide subtasks";
  subtaskToggle.setAttribute("aria-pressed", String(hideSubtasks));
}

const deskPods = [112, 240, 368, 496, 624]
  .flatMap((y) => [500, 700].map((x) => [x, y]))
  .concat([[904, 532], [1082, 532], [904, 644], [1082, 644]]);

// The huddle and pantry use these same anchors for chairs and bots.
const officeSlots = {
  todo: [
    ...[114, 403].flatMap((y) => [124, 178, 232, 286].map((x) => [x, y])),
    ...[148, 203, 258, 313, 368].flatMap((y) => [68, 342].map((x) => [x, y])),
  ],
  in_progress: deskPods.flatMap(([x, y]) => [[x - 32, y + 42], [x + 32, y + 42]]),
  to_review: [306, 352, 398, 444].flatMap((y) => [902, 966, 1030, 1094].map((x) => [x, y])),
  blocked: [
    ...[60, 118, 176, 234, 292, 350].map((x) => [x, 522]),
    ...[610, 693].flatMap((y) => [64, 120, 176, 258, 324].map((x) => [x, y])),
  ],
};

function svgNode(tag, attrs = {}, text) {
  const node = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(name, value);
  }
  if (text !== undefined) node.textContent = text;
  return node;
}

function box(x, y, width, height, fill, attrs = {}) {
  // Snap every rect to whole units and drop corner rounding: the office is pixel art.
  const { rx, ...rest } = attrs;
  return svgNode("rect", {
    x: Math.round(x), y: Math.round(y),
    width: Math.round(width), height: Math.round(height), fill, ...rest,
  });
}

function svgGroup(attrs = {}, ...children) {
  const group = svgNode("g", attrs);
  for (const child of children.flat()) if (child) group.append(child);
  return group;
}

function officeText(x, y, label, attrs = {}) {
  return svgNode("text", { x, y, ...attrs }, label);
}

function officePattern(id, width, height, base, details) {
  const pattern = svgNode("pattern", { id, width, height, patternUnits: "userSpaceOnUse" });
  pattern.append(box(0, 0, width, height, base));
  for (const detail of details) pattern.append(detail);
  return pattern;
}

function drawPlant(x, y, scale = 1) {
  return svgGroup({ transform: `translate(${x} ${y}) scale(${scale})`, class: "office-plant" },
    box(6, 24, 20, 15, "#a2593f", { rx: 2, stroke: "#4e4035", "stroke-width": 1.5 }),
    box(3, 21, 26, 5, "#bd7554", { rx: 2, stroke: "#4e4035", "stroke-width": 1.5 }),
    box(13, 12, 7, 11, "#4a7f4f"),
    box(7, 15, 8, 9, "#5c935f"),
    box(20, 15, 7, 10, "#517f56"),
    box(14, 7, 6, 8, "#74a86b"),
    box(15, 12, 2, 8, "#a5cc90"),
  );
}

function drawChair(x, y, color = "#5f7483") {
  return svgGroup({ class: "office-chair" },
    box(x - 15, y + 7, 30, 14, color, { rx: 4, stroke: "#4b3f36", "stroke-width": 1.5 }),
    box(x - 10, y + 10, 20, 6, "#8397a5", { rx: 2 }),
  );
}

function drawBotChair(x, y, frame, cushion) {
  return svgGroup({ class: "office-chair", transform: `translate(${x} ${y})` },
    box(-21, 0, 42, 21, frame, { stroke: "#4b3f36", "stroke-width": 1.5 }),
    box(-16, 3, 32, 15, cushion),
    box(-23, 2, 5, 15, frame, { stroke: "#4b3f36" }),
    box(18, 2, 5, 15, frame, { stroke: "#4b3f36" }),
  );
}

function drawDeskPod(cx, deskY) {
  return svgGroup({ class: "office-desk" },
    box(cx - 78, deskY + 8, 156, 44, "#c7bda8", { rx: 6, opacity: .35 }),
    drawChair(cx - 32, deskY + 31), drawChair(cx + 32, deskY + 31),
    box(cx - 70, deskY + 3, 140, 31, "#dcc9a4", { rx: 3, stroke: "#4e4035", "stroke-width": 2 }),
    box(cx - 66, deskY + 6, 132, 5, "#f3e8d2"),
    box(cx - 66, deskY + 27, 132, 4, "#b5a382"),
    box(cx - 48, deskY + 8, 30, 14, "#334654", { rx: 2, stroke: "#25313c", "stroke-width": 1.5 }),
    box(cx - 44, deskY + 11, 20, 2, "#718897"),
    box(cx - 37, deskY + 22, 8, 3, "#263239"),
    box(cx + 18, deskY + 8, 30, 14, "#334654", { rx: 2, stroke: "#25313c", "stroke-width": 1.5 }),
    box(cx + 22, deskY + 11, 20, 2, "#718897"),
    box(cx + 29, deskY + 22, 8, 3, "#263239"),
    box(cx - 8, deskY + 24, 16, 4, "#f4ecd9", { rx: 1, stroke: "#5f5044", "stroke-width": 1 }),
  );
}

function drawZoneSign(status, x, y, count, shown) {
  const state = states[status];
  const tally = count > shown ? `×${shown} +${count - shown}` : `×${count}`;
  const sign = svgGroup({ class: `office-plaque status-${status.replaceAll("_", "-")}`, transform: `translate(${x} ${y})` },
    box(2, 4, 172, 34, "#3d352b", { opacity: .2, rx: 3 }),
    box(0, 0, 172, 34, "#fff7e6", { rx: 3, stroke: "#4e4035", "stroke-width": 1.5 }),
    box(0, 0, 5, 34, "var(--status)"),
    officeText(13, 15, state.title.toUpperCase(), { class: "office-plaque-status" }),
    officeText(13, 27, board.office_map.zones[status].label.toUpperCase(), { class: "office-plaque-room" }),
    officeText(160, 21, tally, { class: "office-plaque-count" }),
  );
  return sign;
}

function officeStatic() {
  const defs = svgNode("defs");
  defs.append(
    officePattern("office-tile", 32, 32, "#ddd8cb", [
      box(0, 0, 32, 1, "#cfc9b9"), box(0, 0, 1, 32, "#cfc9b9"), box(2, 2, 9, 1, "#eae5da"),
    ]),
    officePattern("office-huddle-floor", 34, 34, "#ccd4b7", [
      box(0, 0, 17, 17, "#c2cbab"), box(17, 17, 17, 17, "#c2cbab"),
      svgNode("path", { d: "M34 0H0V34", fill: "none", stroke: "#b2bd9d", "stroke-width": 1 }),
    ]),
    officePattern("office-wood", 76, 26, "#c9a271", [
      box(0, 0, 76, 2, "#d7b283"), box(0, 12, 76, 2, "#b98f5f"),
      box(18, 2, 2, 10, "#b28b5b"), box(50, 14, 2, 10, "#b28b5b"),
    ]),
  );
  const root = svgGroup({ class: "office-structure" },
    box(8, 18, 1184, 730, "#cbc0aa", { rx: 8 }),
    box(14, 18, 1172, 724, "#3a423a", { rx: 6 }),
    box(24, 28, 1152, 702, "url(#office-tile)"),
  );
  return { defs, root };
}

function drawFurniture() {
  const { zones: { todo, in_progress, blocked }, owner_office: ownerOffice } = board.office_map;
  const furniture = svgGroup({ class: "office-furniture" });

  const todoGroup = svgGroup({ class: "office-zone-items office-huddle" },
    box(todo.x + 2, todo.y + 2, todo.w - 4, todo.h - 4, "url(#office-huddle-floor)", { rx: 5, stroke: "#92876e", "stroke-width": 2, class: "office-zone" }),
    svgGroup({ class: "office-meeting-table" },
      box(117, 151, 176, 222, "#d5c3a1", { stroke: "#a69472", "stroke-width": 1.5 }),
      box(123, 154, 164, 212, "#c8a26c", { stroke: "#5b4a3c", "stroke-width": 2 }),
      box(127, 159, 156, 5, "#e3c797"), box(127, 358, 156, 5, "#a07c4c"),
      box(151, 230, 72, 42, "#f8f2dd", { stroke: "#776552" }),
      box(159, 238, 45, 3, "#9a8a77"), box(159, 246, 55, 3, "#9a8a77"),
      box(159, 254, 30, 3, "#9a8a77"),
      box(243, 194, 18, 23, "#6f9a75", { stroke: "#4b6b52" }),
      box(246, 197, 11, 3, "#add0a3"),
      box(225, 311, 29, 18, "#f5e6c7", { stroke: "#776552" }),
      box(231, 317, 17, 2, "#9a8a77"),
    ),
    officeSlots.todo.map(([x, y]) => drawBotChair(x, y, "#6d5a49", "#a48d70")),
    // Whiteboard and sticky notes.
    box(231, 42, 120, 42, "#7a8b94", { stroke: "#4e5c66", "stroke-width": 2 }),
    box(238, 48, 106, 30, "#fffaf0"),
    box(246, 53, 12, 10, "#f0b27a"), box(264, 53, 12, 10, "#8fb7a0"),
    box(282, 53, 12, 10, "#e5a17d"), box(246, 67, 58, 3, "#a99d8b"),
    box(246, 73, 34, 3, "#a99d8b"),
    drawPlant(352, 38, .8),
  );

  const workGroup = svgGroup({ class: "office-zone-items" },
    box(in_progress.x + 2, in_progress.y + 2, in_progress.w - 4, in_progress.h - 4, "url(#office-tile)", { rx: 5, stroke: "#a49a84", "stroke-width": 2, class: "office-zone" }),
    ...deskPods.map(([cx, deskY]) => drawDeskPod(cx, deskY)),
    drawPlant(408, 688, .9), drawPlant(1144, 688, .9), drawPlant(790, 34, .9),
    // Water cooler.
    box(1136, 62, 24, 34, "#d9ddd8", { rx: 3, stroke: "#5a655f", "stroke-width": 1.5 }),
    box(1140, 56, 16, 10, "#9fd0df", { rx: 2, stroke: "#5a655f", "stroke-width": 1 }),
    box(1140, 74, 16, 6, "#e8e8e2"),
  );

  const reviewGroup = svgGroup({ class: "office-zone-items" },
    // Owner office interior — walls standing on the shared open floor.
    box(ownerOffice.x, ownerOffice.y, ownerOffice.w, ownerOffice.h, "#f6e3d2", { rx: 5, stroke: "#8b6650", "stroke-width": 3 }),
    box(866, 46, 118, 26, "#d1aa78", { rx: 3, stroke: "#5b463a", "stroke-width": 2 }),
    [874, 896, 918, 940].map((x, index) => box(x, 51, 12, 16, ["#7f9d8a", "#b47c62", "#6d7fa3", "#c7a86a"][index], { rx: 2 })),
    box(1018, 84, 118, 26, "#d1aa78", { rx: 3, stroke: "#5b463a", "stroke-width": 2 }),
    box(1026, 130, 102, 30, "#dfc39a", { rx: 3, stroke: "#5b463a", "stroke-width": 2 }),
    box(1032, 135, 90, 5, "#f0dcb8"), box(1032, 152, 90, 4, "#b99b74"),
    box(1068, 118, 26, 15, "#34465a", { rx: 2, stroke: "#25313f", "stroke-width": 1.5 }),
    box(1040, 140, 22, 10, "#fff5dc", { rx: 2, stroke: "#6d5a45", "stroke-width": 1 }),
    officeText(1051, 148, "YOU", { class: "office-nameplate" }),
    box(1108, 138, 10, 10, "#b35a41", { rx: 2, stroke: "#6d4034", "stroke-width": 1 }),
    drawChair(1058, 113, "#7d5a4e"),
    drawPlant(1112, 80, .85), drawPlant(872, 90, .85),
    drawHuman(1058, 106),
    // Door in the bottom wall; the review queue waits outside on the open floor.
    box(950, 216, 56, 8, "#6e5848", { rx: 2 }),
    box(956, 218, 44, 5, "#f8eadb"),
    box(1002, 218, 8, 30, "#a06c4c", { rx: 2 }),
    officeText(1128, 61, ownerOffice.label.toUpperCase(), { class: "office-plaque-status", "text-anchor": "end" }),
    // Floor markers, not walls or a second floor surface.
    officeSlots.to_review.map(([x, y]) => box(x - 15, y + 17, 30, 5, "#bb927b")),
  );

  const pantryGroup = svgGroup({ class: "office-zone-items office-pantry" },
    box(blocked.x + 2, blocked.y + 2, blocked.w - 4, blocked.h - 4, "url(#office-wood)", { rx: 5, stroke: "#9d7a52", "stroke-width": 2, class: "office-zone" }),
    svgGroup({ class: "office-tv" },
      box(244, 458, 96, 34, "#2f3438", { stroke: "#1f2428", "stroke-width": 2 }),
      box(250, 463, 84, 22, "#6ea6bf"),
      box(254, 467, 24, 10, "#9cc9db"), box(282, 467, 9, 4, "#9cc9db"),
      box(327, 488, 4, 2, "#b8daac"),
    ),
    svgGroup({ class: "office-coffee-counter" },
      box(48, 561, 132, 28, "#e5d7bd", { stroke: "#5b493a", "stroke-width": 2 }),
      box(50, 563, 128, 4, "#f7ecd6"), box(50, 584, 128, 3, "#bfa87f"),
      box(58, 566, 34, 17, "#3f4a48"), box(64, 568, 22, 4, "#667a75"),
      box(68, 574, 14, 4, "#222a28"), box(70, 577, 10, 4, "#f3e5c8"),
      [108, 128, 148].map((x) => box(x, 572, 10, 8, "#f5ead0", { stroke: "#7d6247" })),
    ),
    svgGroup({ class: "office-fridge" },
      box(185, 560, 35, 29, "#d6d8d0", { stroke: "#68716b", "stroke-width": 2 }),
      box(188, 572, 29, 2, "#a5a8a1"), box(211, 563, 4, 7, "#7c837d"), box(211, 576, 4, 10, "#7c837d"),
    ),
    svgGroup({ class: "office-sofa" },
      box(226, 561, 134, 28, "#5b816f", { stroke: "#3f5d4e", "stroke-width": 2 }),
      [241, 301].map((x) => box(x, 570, 42, 15, "#6d9683")),
      box(222, 560, 12, 30, "#4d6e5e"), box(352, 560, 12, 30, "#4d6e5e"),
    ),
    svgGroup({ class: "office-game-table" },
      box(49, 649, 136, 22, "#b78554", { stroke: "#5b4a3c", "stroke-width": 2 }),
      box(53, 651, 128, 4, "#dcae7d"),
      [74, 99, 124, 149].map((x, index) => box(x, 657, 10, 10, ["#e4d7b4", "#a9b795", "#c98a6c", "#a8bccc"][index], { stroke: "#6a5645" })),
    ),
    svgGroup({ class: "office-coffee-table" },
      box(235, 649, 113, 22, "#b78454", { stroke: "#5b4a3c", "stroke-width": 2 }),
      box(239, 651, 105, 4, "#e0b98a"),
      [255, 307].map((x) => svgGroup({}, box(x, 658, 18, 8, "#455363"), box(x + 3, 660, 3, 3, "#e3bb80"), box(x + 12, 660, 3, 3, "#98c2ad"))),
    ),
    officeSlots.blocked.map(([x, y]) => drawBotChair(x, y, "#6e5340", "#ab8969")),
    drawPlant(348, 458, .8),
  );

  return svgGroup({ class: "office-items" }, todoGroup, workGroup, reviewGroup, pantryGroup);
}

function drawHuman(x, y) {
  return svgGroup({ class: "office-human", transform: `translate(${x} ${y})`, "aria-hidden": "true" },
    // Sitting figure behind the desk: chair back, torso, arms, head.
    box(-13, -2, 26, 20, "#4d6e5e", { stroke: "#355044", "stroke-width": 2 }),
    box(-10, 2, 20, 16, "#3f6a8a", { stroke: "#2c4a61", "stroke-width": 2 }),
    box(-10, 9, 5, 8, "#e8b48c"),
    box(5, 9, 5, 8, "#e8b48c"),
    box(-8, -16, 16, 15, "#e8b48c", { stroke: "#a9764f", "stroke-width": 1.5 }),
    box(-9, -21, 18, 8, "#3d3430"),
    box(-8, -15, 16, 4, "#3d3430"),
    box(-5, -9, 3, 3, "#2a2320"),
    box(2, -9, 3, 3, "#2a2320"),
    box(-2, -4, 4, 2, "#b06a4f"),
  );
}

function officePosition(status, index) {
  return officeSlots[status][index];
}

const botPalettes = [
  { body: "#f0b050", shade: "#c9853a", line: "#5b3a17", inner: "#e07a4d" },
  { body: "#63b3a0", shade: "#3f8a7b", line: "#1f4a41", inner: "#f2a3b5" },
  { body: "#8fb573", shade: "#6a9152", line: "#33512a", inner: "#e8c86a" },
  { body: "#a48cc4", shade: "#7f66a0", line: "#463561", inner: "#f2c2d1" },
  { body: "#ef8f78", shade: "#c96a55", line: "#6b3226", inner: "#f7d9a8" },
  { body: "#7d92c4", shade: "#5a6fa0", line: "#2f3c60", inner: "#c4d2f0" },
];
const botAccessorySets = {
  todo: ["glasses", "bowtie", "cap", "sticky", "shades", "tie"],
  in_progress: ["headphones", "glasses", "laptop", "shades", "tie", "cap"],
  to_review: ["clipboard", "glasses", "bowtie", "shades", "cap"],
  blocked: [null],
};

function botAccessory(task, status) {
  const set = botAccessorySets[status];
  return set[task.id % set.length];
}

function drawBotAccessory(kind, palette) {
  const frame = { stroke: "#332b24", "stroke-width": 1.4, rx: 1 };
  switch (kind) {
    case "glasses":
      return svgGroup({ class: "bot-prop bot-prop--glasses" },
        box(-12, -9, 8, 6, "#eef4f6", frame), box(4, -9, 8, 6, "#eef4f6", frame), box(-4, -7, 8, 2, "#332b24"));
    case "shades":
      return svgGroup({ class: "bot-prop bot-prop--shades" },
        box(-12, -9, 8, 6, "#252420", { rx: 1 }), box(4, -9, 8, 6, "#252420", { rx: 1 }),
        box(-4, -7, 8, 2, "#252420"), box(-10, -8, 2, 2, "#8d867c"));
    case "bowtie":
      return svgGroup({ class: "bot-prop bot-prop--bowtie" },
        box(-7, 7, 6, 5, palette.inner, { stroke: palette.line, "stroke-width": 1.2, rx: 1 }),
        box(1, 7, 6, 5, palette.inner, { stroke: palette.line, "stroke-width": 1.2, rx: 1 }),
        box(-1.5, 8, 3, 3, palette.shade));
    case "tie":
      return svgGroup({ class: "bot-prop bot-prop--tie" },
        box(-2, 3, 4, 4, palette.inner, { stroke: palette.line, "stroke-width": 1.2, rx: 1 }),
        box(-1.5, 7, 3, 7, palette.inner, { stroke: palette.line, "stroke-width": 1.2 }));
    case "headphones":
      return svgGroup({ class: "bot-prop bot-prop--headphones" },
        box(-17, -18, 34, 3.5, "#3a352f", { rx: 1.5 }),
        box(-20, -9, 6, 9, "#3a352f", { stroke: "#241f1b", "stroke-width": 1, rx: 2 }),
        box(14, -9, 6, 9, "#3a352f", { stroke: "#241f1b", "stroke-width": 1, rx: 2 }));
    case "cap":
      return svgGroup({ class: "bot-prop bot-prop--cap" },
        box(-7, -24, 14, 8, palette.inner, { stroke: palette.line, "stroke-width": 1.5, rx: 2 }),
        box(-11, -17, 22, 3, palette.inner, { stroke: palette.line, "stroke-width": 1.5, rx: 1 }));
    case "laptop":
      return svgGroup({ class: "bot-prop bot-prop--laptop" },
        box(-12, -1, 24, 14, "#4a545e", { stroke: "#2b3238", "stroke-width": 1.5, rx: 1 }),
        box(-9, 1, 18, 8, "#cfe3ec"));
    case "clipboard":
      return svgGroup({ class: "bot-prop bot-prop--clipboard", transform: "translate(15 -3)" },
        box(-5, -7, 11, 15, "#f6ead1", { stroke: "#6d5a45", "stroke-width": 1.2, rx: 1 }),
        box(-2.5, -9, 6, 3.5, "#8a7a66", { rx: 1 }),
        box(-2, -2, 7, 1.5, "#a6987f"), box(-2, 2, 7, 1.5, "#a6987f"));
    case "sticky":
      return svgGroup({ class: "bot-prop bot-prop--sticky" },
        box(6, 1, 8, 8, "#f7df8a", { stroke: "#b39b4e", "stroke-width": 1, rx: 1 }),
        box(6, 6, 8, 1.5, "#e3c96a"));
    default:
      return null;
  }
}

function drawBotSprite(palette, status) {
  const sitting = status === "todo" || status === "blocked";
  const bodyY = status === "blocked" ? -14 : -18;
  const legY = bodyY + 26;
  const legHeight = sitting ? 6 : 10;
  const stroke = { stroke: palette.line, "stroke-width": 2 };
  // Four square legs under a flat body: the classic square Claude-crab silhouette.
  const legs = svgGroup({ class: "bot-foot" },
    box(-20, legY, 6, legHeight, palette.body, stroke),
    box(-9, legY, 6, legHeight, palette.body, stroke),
    box(3, legY, 6, legHeight, palette.body, stroke),
    box(14, legY, 6, legHeight, palette.body, stroke),
  );
  const arms = svgGroup({ class: "bot-arm" },
    box(-30, bodyY + 8, 7, 12, palette.body, stroke),
    box(23, bodyY + 8, 7, 12, palette.body, stroke),
  );
  const body = svgGroup({ class: "bot-body" },
    box(-24, bodyY, 48, 26, palette.body, { stroke: palette.line, "stroke-width": 2.5 }),
    box(-24, bodyY + 20, 48, 6, palette.shade, { opacity: .45 }),
    box(-13, bodyY + 7, 6, 8, "#1d1b18", { class: "bot-eye" }),
    box(7, bodyY + 7, 6, 8, "#1d1b18", { class: "bot-eye" }),
  );
  return svgGroup({ class: "bot-sprite" }, legs, arms, body);
}

function drawBotProp(status, index, accessory) {
  if (status === "to_review" && accessory !== "clipboard") {
    return svgGroup({ class: "bot-prop bot-prop--paper", transform: "translate(15 -1)" },
      box(-4, -6, 10, 13, "#fff6dd", { rx: 1, stroke: "#6d5a45", "stroke-width": 1 }),
      box(-2, -3, 6, 2, "#a6987f"), box(-2, 1, 6, 2, "#a6987f"),
    );
  }
  if (status === "blocked" && index < 4) {
    return svgGroup({ class: "bot-prop bot-prop--coffee", transform: "translate(13 1)" },
      box(-5, -4, 12, 11, "#f6ead1", { rx: 2, stroke: "#6d5a45", "stroke-width": 1.2 }),
      box(7, -1, 4, 5, "#6d5a45", { rx: 2, fill: "none", stroke: "#6d5a45", "stroke-width": 1.2 }),
      box(-3, -1, 8, 2, "#a26a45"),
      svgGroup({ class: "bot-cup-steam" }, box(-2, -10, 2, 4, "#fff6e4"), box(2, -12, 2, 5, "#fff6e4")),
    );
  }
  if (status === "blocked") {
    return svgGroup({ class: "bot-prop bot-prop--game", transform: "translate(10 2)" },
      box(-8, -4, 18, 8, "#3e4c58", { rx: 3, stroke: "#2b3540", "stroke-width": 1.2 }),
      box(-4, -2, 3, 3, "#f2b96d"), box(3, -2, 3, 3, "#8fd0c4"),
    );
  }
  return null;
}

function drawBotFx(status, index) {
  if (status === "todo") {
    return svgGroup({ class: "bot-fx bot-fx--idea" }, box(16, -20, 3, 3, "#fff3d8"), box(21, -23, 4, 4, "#fff3d8"), box(27, -26, 4, 4, "#fff3d8"));
  }
  if (status === "in_progress") {
    return svgGroup({ class: "bot-fx bot-fx--work" }, box(19, 5, 5, 2, "#ffe9b8"), box(23, 0, 4, 2, "#ffd487"), box(25, -5, 3, 2, "#ffe9b8"));
  }
  if (status === "blocked" && index >= 4) {
    return svgGroup({ class: "bot-fx bot-fx--game" }, box(24, -18, 3, 3, "#f7d78d"), box(28, -13, 2, 2, "#fff0b8"));
  }
  return null;
}

function drawBotTag(id) {
  const label = String(id).padStart(2, "0");
  const width = Math.max(24, 12 + label.length * 7);
  return svgGroup({ class: "bot-tag-wrap" },
    box(-width / 2, 28, width, 13, "#fff8e8", { rx: 2, stroke: "#57493c", "stroke-width": 1, class: "bot-tag-bg" }),
    officeText(0, 38, label, { class: "bot-tag" }),
  );
}

function drawBot(task, status, index) {
  const [cx, cy] = officePosition(status, index);
  const active = status === "in_progress";
  const accessory = botAccessory(task, status);
  const bot = svgNode("g", {
    class: `office-bot status-${status.replaceAll("_", "-")}${active ? " is-active" : ""}`,
    transform: `translate(${cx} ${cy}) scale(${BOT_SCALE})`, "data-task": task.id, "data-slot": index,
    role: "button", tabindex: "0",
    "aria-label": `${taskRef(task)}: ${task.title}. ${states[status].title}.`,
  });
  bot.append(svgNode("title", {}, `${taskRef(task)} · ${task.title}`));
  const motion = svgNode("g", { class: `bot-motion bot-motion--${status.replaceAll("_", "-")}` });
  motion.append(
    box(-22, 22, 44, 6, "#35281d", { class: "bot-shadow", opacity: .18 }),
    drawBotSprite(botPalettes[task.id % botPalettes.length], status),
    drawBotAccessory(accessory, botPalettes[task.id % botPalettes.length]),
    drawBotProp(status, index, accessory), drawBotFx(status, index), drawBotTag(task.id),
  );
  if (active) motion.append(svgNode("rect", { class: "bot-active-pip", x: -34, y: -24, width: 7, height: 7, fill: "#fff1d6" }));
  bot.append(motion, svgNode("rect", { class: "bot-focus-ring", x: -36, y: -30, width: 72, height: 62 }));
  return bot;
}

function officeLegendButton(status, state, count) {
  const button = elt("button", "office-zone-button");
  button.type = "button";
  button.dataset.room = status;
  button.dataset.status = status;
  button.dataset.focusKey = `legend-${status}`;
  button.setAttribute("aria-pressed", String(status === officeRoom));
  const label = elt("span", "office-zone-title");
  label.append(statusIcon(status), document.createTextNode(state.title));
  button.append(label, elt("span", "office-zone-room", board.office_map.zones[status].label), elt("span", "office-zone-count", `${count}`));
  return button;
}

function renderOffice() {
  if (officeDrag?.moved) return;
  if (!board.office_map) {
    replace(byId("office-rooms"), empty("Office map unavailable.", "Restart the local service to load this version of the office."));
    return;
  }
  const { zones, view_box } = board.office_map;
  const counts = Object.fromEntries(Object.keys(zones).map((status) => [status, tasksAt(status).length]));
  replace(byId("office-legend"), ...Object.keys(zones).map((status) => officeLegendButton(status, states[status], counts[status])));
  const focusedTask = document.querySelector("#office-rooms .office-bot:focus")?.dataset.task;
  const world = svgNode("svg", {
    class: "office-world", viewBox: view_box.join(" "), role: "group",
    "aria-label": "Swarmer Office. The huddle room and pantry are on the left. The open office, your desk, and the review queue outside your door are on the right.",
  });
  const { defs, root } = officeStatic();
  world.append(defs, root, drawFurniture());
  const zoneRects = svgGroup({ class: "office-zone-outlines" });
  for (const [status, zone] of Object.entries(zones)) {
    zoneRects.append(box(zone.x, zone.y, zone.w, zone.h, "none", {
      class: `office-zone-outline${status === officeRoom && status !== "to_review" ? " is-selected" : ""}`, "data-status": status,
    }));
  }
  world.append(zoneRects);
  const bots = svgGroup({ id: "office-bots" });
  for (const status of Object.keys(zones)) {
    tasksAt(status).slice(0, officeSlots[status].length).forEach((task, index) => bots.append(drawBot(task, status, index)));
  }
  world.append(bots);
  Object.entries(zones).forEach(([status, zone]) => {
    const items = svgGroup({ class: "office-labels" });
    items.append(drawZoneSign(status, zone.x + 12, zone.y + 12, counts[status], Math.min(counts[status], officeSlots[status].length)));
    world.append(items);
  });
  replace(byId("office-rooms"), world);
  const focused = focusedTask && byId("office-rooms").querySelector(`[data-task="${CSS.escape(focusedTask)}"]`);
  if (focused) focused.focus({ preventScroll: true });
  byId("office-queue-heading").textContent = zones[officeRoom].label;
  const tasks = tasksAt(officeRoom);
  byId("office-queue-count").textContent = states[officeRoom].title;
  replace(byId("office-task-list"), ...(tasks.length ? tasks.map((task) => reviewCard(task, "office")) : [empty("This area is empty.")]));
}

function showWorker() {
  const worker = board?.worker;
  const demo = worker?.mode === "demo";
  byId("demo-worker-card").hidden = !demo;
  if (!demo) return;
  byId("worker-dot").dataset.state = worker.state;
  byId("worker-title").textContent = workerLabels[worker.state] || "Worker status unavailable";
  const runningTask = board.tasks.find((task) => task.id === worker.task_id);
  const message = runningTask && worker.state === "running" ? `${taskRef(runningTask)} · ${runningTask.title}` : worker.message;
  byId("worker-note").textContent = [worker.mode === "demo" ? "Demo worker." : "", message].filter(Boolean).join(" ");
  const button = byId("worker-toggle");
  button.hidden = false;
  button.disabled = changingWorker;
  button.querySelector("use").setAttribute("href", worker.enabled ? "#i-pause" : "#i-play");
  button.querySelector("span").textContent = worker.enabled ? "Pause demo" : "Resume demo";
}

function render(force = false) {
  if (!board) return;
  const claims = view === "board" ? board.work_state?.in_progress : null;
  const key = JSON.stringify([view, officeRoom, byId("priority-filter").value, [...tagFilter], hideSubtasks, showDone, board.tasks, claims]);
  if (!force && key === renderedKey) return;
  renderedKey = key;
  const reviews = tasksAt("to_review").length;
  const count = byId("nav-review-count");
  count.hidden = !reviews;
  count.textContent = reviews;
  if (view === "inbox") renderInbox();
  if (view === "board") renderBoard();
  if (view === "office" && !officeDrag?.moved) renderOffice();
}

async function refreshArchive(page = archivePage) {
  archivePage = page;
  const request = ++archiveRequest;
  try {
    const { work_state: _queue, ...fresh } = await api(`/api/archive?page=${page}`);
    if (request !== archiveRequest || view !== "archive") return;
    archivePage = fresh.page;
    if (JSON.stringify(fresh) === JSON.stringify(archive)) return;
    archive = fresh;
    byId("archive-count").textContent = `${fresh.total} archived`;
    const cards = fresh.tasks.map((task) => {
      const card = reviewCard(task, "archive");
      const date = elt("time", "review-card-summary", `Completed ${new Date(task.completed_at).toLocaleDateString()}`);
      date.dateTime = task.completed_at;
      card.querySelector(".review-card-content").append(elt("span", "board-card-ref", taskRef(task)), date);
      return card;
    });
    replace(byId("archive-list"), ...(cards.length ? cards : [empty("No archived tasks.", "Tasks appear here after more than 30 days in Done.")]));
    const pages = Math.max(1, Math.ceil(fresh.total / fresh.page_size));
    byId("archive-pages").hidden = pages === 1;
    byId("archive-page").textContent = `Page ${fresh.page} of ${pages}`;
    byId("archive-prev").disabled = fresh.page <= 1;
    byId("archive-next").disabled = fresh.page >= pages;
  } catch {
    if (request === archiveRequest && view === "archive" && !archive) {
      replace(byId("archive-list"), empty("Cannot reach the archive.", "Task Swarmer will try again automatically."));
    }
  }
}

byId("archive-prev").addEventListener("click", () => refreshArchive(archive.page - 1));
byId("archive-next").addEventListener("click", () => refreshArchive(archive.page + 1));

function setCopyTaskLink(control, ref) {
  control.dataset.copyTaskLink = ref;
  control.title = `Copy link to ${ref}`;
  control.setAttribute("aria-label", control.title);
}

async function copyText(value, failure = "Clipboard unavailable. Select the text to copy it.") {
  try {
    await navigator.clipboard.writeText(value);
    flash("Copied to clipboard.");
  } catch {
    flash(failure);
  }
}

const skillCommand = byId("skill-command");
const apiBase = byId("api-base");
byId("view-guide").addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy]");
  if (button) copyText(byId(button.dataset.copy).textContent);
});

let hookEntries = [];
let hooksLoaded = false;
let savingHooks = false;

function renderHooks() {
  const list = byId("hook-list");
  list.replaceChildren(...hookEntries.map((entry) => {
    const item = elt("div", "hook-item");
    item.dataset.event = entry.event;
    const head = elt("div", "hook-head");
    const label = elt("label", "hook-label", entry.label);
    const inputId = `hook-${entry.event}`;
    label.htmlFor = inputId;
    const badge = elt("span", "hook-badge", "Custom");
    const useDefault = elt("button", "text-button", "Use default");
    useDefault.type = "button";
    useDefault.dataset.hookDefault = entry.event;
    head.append(label, elt("code", "hook-event", entry.event), badge, useDefault);
    const textarea = elt("textarea");
    textarea.id = inputId;
    textarea.rows = 3;
    textarea.maxLength = 4000;
    textarea.value = entry.prompt;
    const sync = () => { badge.hidden = textarea.value.trim() === entry.default; };
    textarea.addEventListener("input", sync);
    item.append(head, elt("p", "field-hint", entry.description), textarea);
    sync();
    return item;
  }));
}

async function loadHooks() {
  if (hooksLoaded) return;
  try {
    const data = await api("/api/hooks");
    hookEntries = data.hooks;
    hooksLoaded = true;
    renderHooks();
    setError("hook-error");
  } catch {
    if (!hooksLoaded) replace(byId("hook-list"), empty("Cannot load agent hooks.", "Task Swarmer will retry when you reopen this page."));
  }
}

function syncHookItems() {
  for (const item of byId("hook-list").querySelectorAll(".hook-item")) {
    const entry = hookEntries.find((candidate) => candidate.event === item.dataset.event);
    const textarea = item.querySelector("textarea");
    if (entry && textarea) textarea.dispatchEvent(new Event("input"));
  }
}

byId("hook-form").addEventListener("click", (event) => {
  const button = event.target.closest("[data-hook-default]");
  if (!button) return;
  const item = button.closest(".hook-item");
  const entry = hookEntries.find((candidate) => candidate.event === button.dataset.hookDefault);
  const textarea = item?.querySelector("textarea");
  if (!entry || !textarea) return;
  textarea.value = entry.default;
  textarea.dispatchEvent(new Event("input"));
});

byId("hook-reset").addEventListener("click", () => {
  for (const item of byId("hook-list").querySelectorAll(".hook-item")) {
    const entry = hookEntries.find((candidate) => candidate.event === item.dataset.event);
    const textarea = item.querySelector("textarea");
    if (entry && textarea) textarea.value = entry.default;
  }
  syncHookItems();
  setError("hook-error");
});

byId("hook-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (savingHooks) return;
  const hooks = {};
  for (const item of byId("hook-list").querySelectorAll(".hook-item")) {
    const textarea = item.querySelector("textarea");
    if (textarea) hooks[item.dataset.event] = textarea.value;
  }
  if (!Object.keys(hooks).length) return;
  savingHooks = true;
  byId("hook-save").disabled = true;
  setError("hook-error");
  try {
    const data = await api("/api/hooks", { hooks });
    hookEntries = data.hooks;
    hooksLoaded = true;
    renderHooks();
    flash("Agent hooks saved.");
  } catch (error) {
    setError("hook-error", error.message || "Could not save agent hooks.");
  } finally {
    savingHooks = false;
    byId("hook-save").disabled = false;
  }
});

function scrollColumn(status) {
  const container = byId("board-columns");
  const column = byId(`column-${status}`);
  if (column) container.scrollLeft += column.getBoundingClientRect().left - container.getBoundingClientRect().left;
}

function taskIdFromUrl(url = location) {
  const match = url.pathname === boardPath && /^#PR-([0-9]{1,16})$/.exec(url.hash);
  const id = match ? Number(match[1]) : null;
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

function showBoardTarget() {
  const id = taskIdFromUrl();
  if (id === null) {
    const [name, status] = location.hash.slice(1).split("/");
    if (name === "board" && Object.hasOwn(states, status)) scrollColumn(status);
    return;
  }
  if (taskDialog.open && selectedId === id) return;
  const task = board.tasks.find((item) => item.id === id);
  const priority = byId("priority-filter");
  if (task && priority.value !== "all" && priority.value !== task.priority) {
    priority.value = "all";
    render();
  }
  if (task && task.status === "done" && !showDone) {
    showDone = true;
    storeFlag("showDone", true);
    render(true);
  }
  taskDialog.close();
  if (task) scrollColumn(task.status);
  const card = byId("board-columns").querySelector(`.board-card[data-task="${id}"]`);
  card?.scrollIntoView({ block: "center", inline: "nearest" });
  card?.focus({ preventScroll: true });
  openTask(id);
}

function setRoute(event) {
  let [name] = location.hash.slice(1).split("/");
  name = viewAliases[name] || name;
  view = Object.hasOwn(views, name) ? name : (location.pathname === boardPath ? "board" : "inbox");
  if (event && taskIdFromUrl(new URL(event.oldURL)) !== null && taskIdFromUrl() === null) taskDialog.close();
  for (const tab of document.querySelectorAll("[data-view]")) {
    const active = tab.dataset.view === view;
    byId(`view-${tab.dataset.view}`).hidden = !active;
    if (active) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  byId("crumb-view").textContent = views[view];
  if (view === "archive") refreshArchive();
  if (view === "settings") loadHooks();
  render(true);
  if (board && view === "board") showBoardTarget();
}

async function api(url, body) {
  const response = await fetch(url, {
    cache: "no-store",
    ...(body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error || `Request failed (${response.status}).`), { status: response.status });
  return data;
}

function flash(message) {
  const toast = byId("toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 3900);
}

function connection(connected) {
  byId("connection").dataset.state = connected ? "live" : "offline";
  byId("connection-label").textContent = connected ? `Local · ${board.demo_data ? "demo" : "live"}` : "Disconnected";
}

async function refreshBoard() {
  const request = ++boardRequest;
  try {
    const fresh = await api("/api/board");
    if (request !== boardRequest) return;
    const first = !board;
    board = fresh;
    // The server supplies the exact skill install command and API address for the guide.
    if (board.skill_command) skillCommand.textContent = board.skill_command;
    if (board.api_base) apiBase.textContent = board.api_base;
    const suggestions = tagCounts().map(([tag]) => tag);
    if (suggestions.join(",") !== tagSuggestions.join(",")) {
      tagSuggestions = suggestions;
      byId("tag-suggestions").replaceChildren(...suggestions.map((tag) => {
        const option = elt("option");
        option.value = tag;
        return option;
      }));
    }
    byId("demo-banner").hidden = !board.demo_data;
    connection(true);
    render();
    showWorker();
    if (view === "archive") refreshArchive();
    const selected = board.tasks.find((task) => task.id === selectedId);
    if (selectedId !== null && !sendingAction && (!selected || selected.version !== selectedVersion)) await refreshTask(selectedId, false);
    if (first && view === "board") showBoardTarget();
  } catch {
    if (request !== boardRequest) return;
    connection(false);
    if (!board) for (const id of ["review-list", "board-columns", "office-rooms"]) replace(byId(id), empty("Cannot reach the local service.", "Task Swarmer will try again automatically."));
  }
}

function setError(id, text = "") {
  const node = byId(id);
  node.hidden = !text;
  node.textContent = text;
}

function copyBlock(label, text) {
  const block = elt("section", "detail-block");
  block.append(elt("h3", "", label), elt("p", "detail-copy", text));
  return block;
}

function nestedTask(task, scope) {
  const item = taskButton(task, "nested-task", scope);
  item.append(statusIcon(task.status, true), elt("span", "", `${taskRef(task)} · ${task.title}`), glyph("i-chevron"));
  return item;
}

function reviewNote(review) {
  const note = elt("section", "detail-block review-note");
  note.append(elt("h3", "", outcomeLabels[review.outcome] || "Agent review"));
  if (review.summary) note.append(elt("p", "detail-copy", review.summary));
  if (review.decision) note.append(elt("p", "detail-copy", review.decision));
  if (review.evidence?.length) {
    const list = elt("ul", "evidence-list");
    for (const item of review.evidence) list.append(elt("li", "", item));
    note.append(list);
  }
  return note;
}

function eventEntry(event) {
  const article = elt("li", "history-event");
  const heading = elt("div", "event-head");
  const label = `${{ human: "You", agent: "Agent", system: "System" }[event.author] || event.author} · ${event.kind.replaceAll("_", " ")}`;
  heading.append(elt("strong", "", label));
  const date = new Date(event.created_at);
  if (!Number.isNaN(date.valueOf())) {
    const time = elt("time", "", date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }));
    time.dateTime = date.toISOString();
    heading.append(time);
  }
  article.append(heading, elt("p", "event-body", event.body));
  return article;
}

function legalActions(task) {
  const server = Array.isArray(task.human_actions) ? task.human_actions.filter((action) => humanActionIds.includes(action)) : [];
  return Array.isArray(task.human_actions) ? server : (fallbackActions[task.status] || []);
}

function updateActions(task) {
  const container = byId("task-action-buttons");
  const actions = legalActions(task);
  const key = JSON.stringify([task.status, actions]);
  if (container.dataset.actions === key) return;
  container.dataset.actions = key;
  const buttons = [["comment", "Comment"]];
  for (const action of actions) {
    const label = {
      todo: task.status === "to_review" ? "Send to TODO" : "Reopen in TODO",
      to_review: "Waiting for me — send to review",
      blocked: "Block (waiting on external)",
      done: task.status === "to_review" ? "Approve done" : "Mark done",
    }[action];
    buttons.push([action, label, action === "done" ? "check" : null]);
  }
  const rendered = buttons.map(([action, label, icon]) => {
    const button = elt("button", `button ${action === "done" ? "primary" : "secondary"}`, label);
    button.type = "submit";
    button.name = "action";
    button.value = action;
    button.dataset.focusKey = `action-${action}`;
    if (action === "comment") button.setAttribute("aria-keyshortcuts", "Meta+Enter");
    if (icon) button.prepend(glyph(`i-${icon}`));
    return button;
  });
  replace(container, ...rendered);
}

function normalizeTag(value) {
  return value.trim().toLowerCase().replace(/[ _]+/g, "-").replace(/[^a-z0-9-]/g, "");
}

function setTagError(message) {
  const error = byId("task-detail").querySelector("[data-tag-error]");
  if (!error) return;
  error.hidden = !message;
  error.textContent = message;
}

async function saveTags(task, tags) {
  if (savingTags) return;
  const clean = [...new Set(tags.map(normalizeTag).filter(Boolean))];
  if (clean.some((tag) => !/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(tag))) {
    setTagError("Tags use 1 to 24 lowercase letters, digits, or dashes.");
    return;
  }
  if (clean.length > 6) {
    setTagError("A task keeps at most 6 tags.");
    return;
  }
  setTagError("");
  if (clean.join(",") === (task.tags || []).join(",")) return;
  savingTags = true;
  try {
    await api(`/api/tasks/${task.id}/tags`, { tags: clean });
    flash("Tags updated.");
    await refreshTask(task.id, false);
    await refreshBoard();
  } catch (error) {
    setTagError(error.message);
  } finally {
    savingTags = false;
  }
}

function tagsBlock(task) {
  const block = elt("section", "detail-block tag-block");
  block.append(elt("h3", "", `Tags (${(task.tags || []).length})`));
  const editor = elt("div", "tag-editor");
  for (const tag of task.tags || []) {
    const chip = elt("span", "pill tag-pill", tag);
    const remove = elt("button", "tag-remove");
    remove.type = "button";
    remove.dataset.removeTag = tag;
    remove.setAttribute("aria-label", `Remove tag ${tag}`);
    remove.append(glyph("i-close"));
    chip.append(remove);
    editor.append(chip);
  }
  const input = elt("input", "tag-input");
  input.type = "text";
  input.maxLength = 24;
  input.placeholder = "Add tag";
  input.spellcheck = false;
  input.autocomplete = "off";
  input.setAttribute("list", "tag-suggestions");
  input.dataset.tagInput = "";
  const add = elt("button", "button secondary tag-add", "Add");
  add.type = "button";
  add.dataset.tagAdd = "";
  const error = elt("p", "form-error");
  error.hidden = true;
  error.dataset.tagError = "";
  error.setAttribute("role", "alert");
  editor.append(input, add);
  block.append(editor, error);
  return block;
}

// A hand-curated board still needs typo fixes: edit the title and brief without a work claim.
function briefBlock(task) {
  const block = elt("section", "detail-block");
  const header = elt("div", "subtask-heading");
  const edit = elt("button", "text-button", "Edit");
  edit.type = "button";
  edit.dataset.editBrief = "";
  edit.dataset.focusKey = "edit-brief";
  header.append(elt("h3", "", "Task brief"), edit);
  block.append(header, task.description ? renderMarkdown(task.description) : elt("p", "detail-copy", "No description yet."));
  const form = elt("form", "brief-form");
  form.hidden = true;
  const titleLabel = elt("label", "field");
  titleLabel.append(elt("span", "", "Title"));
  const titleInput = elt("input", "brief-title-input");
  titleInput.type = "text";
  titleInput.maxLength = 120;
  titleInput.required = true;
  titleInput.value = task.title;
  titleLabel.append(titleInput);
  const descLabel = elt("label", "field");
  descLabel.append(elt("span", "", "Description"));
  const area = elt("textarea", "brief-desc-input");
  area.rows = 5;
  area.maxLength = 4000;
  area.value = task.description || "";
  descLabel.append(area);
  const error = elt("p", "form-error");
  error.hidden = true;
  error.setAttribute("role", "alert");
  const buttons = elt("div", "action-buttons");
  const cancel = elt("button", "button secondary", "Cancel");
  cancel.type = "button";
  cancel.dataset.cancelBrief = "";
  const save = elt("button", "button primary", "Save brief");
  save.type = "submit";
  buttons.append(cancel, save);
  form.append(titleLabel, descLabel, error, buttons);
  edit.addEventListener("click", () => {
    form.hidden = false;
    titleInput.focus({ preventScroll: true });
  });
  cancel.addEventListener("click", () => {
    form.hidden = true;
    titleInput.value = task.title;
    area.value = task.description || "";
    error.hidden = true;
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    saveBrief(task, titleInput.value.trim(), area.value.trim(), error);
  });
  block.append(form);
  return block;
}

async function saveBrief(task, title, description, errorNode) {
  if (savingBrief) return;
  if (!title) {
    errorNode.hidden = false;
    errorNode.textContent = "Enter a title.";
    return;
  }
  savingBrief = true;
  try {
    await api(`/api/tasks/${task.id}/brief`, { version: task.version, title, description });
    flash("Brief updated.");
    await refreshTask(task.id, false);
    await refreshBoard();
  } catch (error) {
    errorNode.hidden = false;
    errorNode.textContent = error.message;
  } finally {
    savingBrief = false;
  }
}

function linksBlock(task) {
  const valid = (Array.isArray(task.links) ? task.links : [])
    .filter((link) => linkKinds[link.kind] && typeof link.url === "string" && link.url.startsWith("https://"));
  const block = elt("section", "detail-block");
  const header = elt("div", "subtask-heading");
  const add = elt("button", "text-button", "Add link");
  add.type = "button";
  add.dataset.addLink = "";
  add.dataset.focusKey = "add-link";
  add.prepend(glyph("i-plus"));
  header.append(elt("h3", "", `Linked context (${valid.length})`), add);
  block.append(header);
  if (valid.length) {
    const list = elt("ul", "link-list");
    for (const link of valid) {
      const item = elt("li", "link-item");
      const anchor = elt("a", "link-url", link.label || link.url);
      anchor.href = link.url;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      anchor.append(glyph("i-external"));
      item.append(elt("span", "pill link-kind", linkKinds[link.kind]), anchor);
      list.append(item);
    }
    block.append(list);
  } else block.append(elt("p", "detail-copy", "No Jira, merge request, or Confluence links yet."));
  return block;
}

function noteBytes(text) { return textEncoder.encode(text).length; }

function refocus(container, previous) {
  const key = previous?.dataset.focusKey;
  if (key) container.querySelector(`[data-focus-key="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
}

function renderNoteList(container) {
  const active = container.contains(document.activeElement) ? document.activeElement : null;
  container.replaceChildren();
  container.append(elt("h3", "", `Local notes (${selectedNotes.length})`));
  container.append(elt("p", "note-hint", "Notes are Markdown files saved on this machine. The agent's context packet carries only their names — the contents stay local unless you paste them into a comment."));
  if (selectedNotes.length) {
    const list = elt("ul", "note-list");
    for (const name of selectedNotes) {
      const item = elt("li");
      const open = elt("button", "note-open", name);
      open.type = "button";
      open.dataset.noteOpen = name;
      open.dataset.focusKey = `note-${name}`;
      open.prepend(glyph("i-note"));
      item.append(open);
      list.append(item);
    }
    container.append(list);
  } else container.append(elt("p", "detail-copy", "No notes yet."));
  const create = elt("div", "note-create");
  const label = elt("label", "field");
  label.append(elt("span", "", "New note name"));
  const input = elt("input", "note-name-input");
  input.type = "text";
  input.maxLength = 67;
  input.placeholder = "context.md";
  input.spellcheck = false;
  input.autocomplete = "off";
  input.dataset.noteName = "";
  input.dataset.focusKey = "note-name";
  input.value = active?.matches("[data-note-name]") ? active.value : "";
  label.append(input);
  const createButton = elt("button", "button secondary", "Create note");
  createButton.type = "button";
  createButton.dataset.noteCreate = "";
  createButton.dataset.focusKey = "note-create";
  create.append(label, createButton);
  container.append(create);
  const error = elt("p", "form-error");
  error.hidden = true;
  error.dataset.noteError = "";
  error.setAttribute("role", "alert");
  container.append(error, elt("p", "note-hint", "Up to 16 notes per task, 16 KiB each. Names are lowercase, like context.md."));
  refocus(container, active);
}

function renderNoteEditor(container) {
  const active = container.contains(document.activeElement) ? document.activeElement : null;
  container.replaceChildren();
  const head = elt("div", "subtask-heading");
  head.append(elt("h3", "", noteState.name));
  const close = elt("button", "text-button", "Close");
  close.type = "button";
  close.dataset.noteClose = "";
  close.dataset.focusKey = "note-close";
  head.append(close);
  container.append(head);
  container.append(elt("p", "note-hint", "Markdown source, saved as plain text. Nothing is rendered as HTML here."));
  const label = elt("label", "field");
  label.append(elt("span", "", "Note body"));
  const area = elt("textarea", "note-editor");
  area.rows = 12;
  area.value = noteState.body;
  area.readOnly = noteBusy;
  area.dataset.noteInput = "";
  area.dataset.focusKey = "note-body";
  label.append(area);
  container.append(label);
  const bytes = noteBytes(noteState.body);
  const meta = elt("p", "note-meta", `${bytes} of 16384 bytes (16 KiB limit)`);
  meta.classList.toggle("over", bytes > 16384);
  meta.dataset.noteMeta = "";
  container.append(meta);
  const error = elt("p", "form-error");
  error.hidden = true;
  error.dataset.noteError = "";
  error.setAttribute("role", "alert");
  container.append(error);
  const buttons = elt("div", "action-buttons");
  if (noteState.revision !== null) {
    const reload = elt("button", "button secondary", "Reload latest");
    reload.type = "button";
    reload.disabled = noteBusy;
    reload.dataset.noteReload = "";
    buttons.append(reload);
  }
  const save = elt("button", "button primary", noteState.revision === null ? "Create note" : "Save note");
  save.type = "button";
  save.dataset.noteSave = "";
  save.dataset.focusKey = "note-save";
  buttons.append(save);
  container.append(buttons);
  refocus(container, active);
}

function renderNotes() {
  const container = byId("task-notes");
  if (selectedId === null) {
    container.hidden = true;
    return;
  }
  if (noteState && noteDirty) {
    container.hidden = false;
    return;
  }
  container.hidden = false;
  if (noteState) renderNoteEditor(container);
  else renderNoteList(container);
}

function setNoteError(text) {
  const node = byId("task-notes").querySelector("[data-note-error]");
  if (!node) return;
  node.hidden = !text;
  node.textContent = text;
}

async function openNote(name, reload = false) {
  if (selectedId === null || !name) return;
  const id = selectedId;
  if (reload && noteState?.name === name && noteDirty
    && !window.confirm("Discard your unsaved edits and load the latest saved version?")) return;
  const request = ++noteRequest;
  try {
    const note = await api(`/api/tasks/${id}/notes/${encodeURIComponent(name)}`);
    if (request !== noteRequest || selectedId !== id) return;
    noteState = { name: note.name, body: note.body, revision: note.revision };
    noteDirty = false;
    renderNotes();
    byId("task-notes").querySelector("textarea")?.focus({ preventScroll: true });
  } catch (error) {
    flash(error.message);
  }
}

function closeNote() {
  noteState = null;
  noteDirty = false;
  renderNotes();
}

function createNoteStart() {
  const input = byId("task-notes").querySelector("[data-note-name]");
  const name = (input?.value || "").trim();
  if (!/^[a-z0-9][a-z0-9_-]{0,63}\.md$/.test(name)) {
    setNoteError("Use 1-64 lowercase letters, digits, dashes, or underscores, ending in .md — e.g. context.md.");
    input?.focus();
    return;
  }
  if (selectedNotes.includes(name)) {
    setNoteError("A note with this name already exists. Open it from the list instead.");
    return;
  }
  setNoteError("");
  noteState = { name, body: "", revision: null };
  noteDirty = false;
  renderNotes();
  byId("task-notes").querySelector("textarea")?.focus({ preventScroll: true });
}

async function saveNote() {
  if (!noteState || noteBusy || selectedId === null) return;
  const bytes = noteBytes(noteState.body);
  if (bytes > 16384) {
    setNoteError(`Notes are limited to 16 KiB. This draft is ${(bytes / 1024).toFixed(1)} KiB.`);
    return;
  }
  noteBusy = true;
  const id = selectedId;
  const draft = noteState;
  const area = byId("task-notes").querySelector("textarea");
  if (area) area.readOnly = true;
  setNoteError("");
  try {
    const saved = await api(`/api/tasks/${id}/notes/${encodeURIComponent(draft.name)}`, { body: draft.body, revision: draft.revision });
    if (selectedId !== id || noteState !== draft) return;
    noteBusy = false;
    noteState = { name: saved.name, body: saved.body, revision: saved.revision };
    noteDirty = false;
    if (!selectedNotes.includes(saved.name)) selectedNotes = [...selectedNotes, saved.name].sort();
    setNoteError("");
    flash("Note saved.");
    renderNotes();
    byId("task-notes").querySelector("[data-note-save]")?.focus({ preventScroll: true });
    return;
  } catch (error) {
    if (selectedId === id && noteState === draft) {
      if (error.status === 409) {
        setNoteError(draft.revision === null
          ? "A note with this name already exists. Close the editor and open it from the list."
          : "This note changed elsewhere. Reload the latest version before saving — your draft is kept until then.");
      } else setNoteError(error.message);
    }
  } finally {
    noteBusy = false;
    const editor = byId("task-notes").querySelector("textarea");
    // Only re-enable and refocus when this same draft is still on screen;
    // a saved or replaced editor manages its own focus.
    if (editor && noteState === draft) {
      editor.readOnly = false;
      editor.focus({ preventScroll: true });
    }
  }
}

function renderDetail(detail) {
  const { task, events, subtasks, parent } = detail;
  const key = JSON.stringify([task, events, subtasks, parent, detail.notes]);
  if (key === renderedDetail) return;
  renderedDetail = key;
  selectedStatus = task.status;
  selectedNotes = Array.isArray(detail.notes) ? detail.notes : [];
  const review = task.status === "to_review" ? JSON.stringify(task.review) : null;
  if (!sendingAction && selectedReview !== null && review !== null && selectedReview !== review) {
    reviewChanged = true;
    setError("task-action-error", "The review changed. Check the latest review before making a decision.");
  }
  selectedReview = review;
  selectedVersion = task.version;
  selectedTask = task;
  const ref = taskRef(task);
  byId("task-dialog-ref").textContent = `${ref} / TASK DETAILS`;
  const copy = byId("task-copy-link");
  setCopyTaskLink(copy, ref);
  copy.hidden = false;
  const title = elt("h2", "", task.title);
  title.id = "task-dialog-title";
  const badges = elt("div", "detail-badges");
  const state = elt("span", "pill");
  state.append(statusIcon(task.status), document.createTextNode(states[task.status].title));
  badges.append(state, elt("span", `pill ${task.priority}`, `${task.priority[0].toUpperCase()}${task.priority.slice(1)} priority`));
  const nodes = [title, badges];
  nodes.push(tagsBlock(task));
  if (task.review) nodes.push(reviewNote(task.review));
  nodes.push(briefBlock(task));
  if (task.summary && task.summary !== task.review?.summary) nodes.push(copyBlock("Working context", task.summary));
  nodes.push(linksBlock(task));
  if (parent) {
    const block = elt("section", "detail-block");
    block.append(elt("h3", "", "Parent task"), nestedTask(parent, "parent"));
    nodes.push(block);
  }
  const children = elt("section", "detail-block");
  const header = elt("div", "subtask-heading");
  const addChild = elt("button", "text-button", "Add subtask");
  addChild.type = "button";
  addChild.dataset.newChild = task.id;
  addChild.dataset.focusKey = "add-child";
  addChild.prepend(glyph("i-plus"));
  header.append(elt("h3", "", `Subtasks (${subtasks.length})`), addChild);
  children.append(header);
  if (subtasks.length) {
    const list = elt("div", "nested-tasks");
    list.append(...subtasks.map((child) => nestedTask(child, "child")));
    children.append(list);
  } else children.append(elt("p", "detail-copy", "No subtasks yet."));
  nodes.push(children);
  replace(byId("task-detail"), ...nodes);
  updateActions(task);
  renderNotes();
  byId("task-compose").hidden = false;
  const list = elt("ol", "history-list");
  list.append(...events.map(eventEntry));
  replace(byId("task-history"), elt("h3", "", "Context and activity"), ...(events.length ? [list] : [elt("p", "detail-copy", "No activity yet.")]));
}

async function refreshTask(id, initial) {
  const request = ++taskRequest;
  try {
    const detail = await api(`/api/tasks/${id}`);
    if (request === taskRequest && id === selectedId) renderDetail(detail);
  } catch (error) {
    if (request !== taskRequest || id !== selectedId || !initial) return;
    replace(byId("task-detail"), Object.assign(elt("h2", "", "Task unavailable"), { id: "task-dialog-title" }), elt("p", "detail-copy", error.message));
  }
}

function openTask(id) {
  const dialog = byId("task-dialog");
  const linkedId = taskIdFromUrl();
  if (linkedId !== null && linkedId !== id) {
    history.replaceState(history.state, "", `#${taskRef({ id })}`);
  }
  selectedId = id;
  selectedVersion = null;
  selectedTask = null;
  selectedReview = null;
  reviewChanged = false;
  renderedDetail = undefined;
  selectedStatus = null;
  selectedNotes = [];
  noteState = null;
  noteDirty = false;
  noteRequest++;
  replyVersion = drafts.get(id)?.version ?? null;
  byId("task-dialog-ref").textContent = "TASK DETAILS";
  byId("task-copy-link").hidden = true;
  replace(byId("task-detail"), Object.assign(elt("h2", "", "Loading task…"), { id: "task-dialog-title" }));
  byId("task-notes").hidden = true;
  byId("task-notes").replaceChildren();
  byId("task-history").replaceChildren();
  byId("task-compose").hidden = true;
  byId("task-reply").value = drafts.get(id)?.text || "";
  setError("task-action-error");
  dialog.querySelector(".task-scroll").scrollTop = 0;
  if (taskPanelWidth) setTaskPanelWidth(taskPanelWidth);
  if (!dialog.open) dialog.showModal();
  refreshTask(id, true);
}

// Task panel: width remembers across visits, resizes from its left edge, closes on a backdrop click.
const taskDialog = byId("task-dialog");
const TASK_WIDTH_MIN = 420;
const TASK_WIDTH_DEFAULT = 760;
const TASK_WIDTH_KEY = "taskPanelWidth";
let taskPanelWidth = 0;
let taskResize = null;
let taskBackdropPress = false;

function taskWidthLimit() {
  return Math.max(TASK_WIDTH_MIN, Math.round(window.innerWidth * 0.96));
}

function setTaskPanelWidth(width) {
  taskPanelWidth = Math.max(TASK_WIDTH_MIN, Math.min(Math.round(width), taskWidthLimit()));
  taskDialog.style.setProperty("--task-width", `${taskPanelWidth}px`);
}

function saveTaskPanelWidth() {
  storePreference(TASK_WIDTH_KEY, String(taskPanelWidth));
}

const savedTaskPanelWidth = Number(storedPreference(TASK_WIDTH_KEY));
if (Number.isFinite(savedTaskPanelWidth) && savedTaskPanelWidth >= TASK_WIDTH_MIN) taskPanelWidth = savedTaskPanelWidth;

byId("task-resize").addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  taskResize = { pointerId: event.pointerId, startX: event.clientX, startWidth: taskDialog.getBoundingClientRect().width };
  event.currentTarget.setPointerCapture(event.pointerId);
  document.body.classList.add("task-resizing");
});
byId("task-resize").addEventListener("pointermove", (event) => {
  if (!taskResize || event.pointerId !== taskResize.pointerId) return;
  // The panel is anchored to the right edge, so dragging the handle left widens it.
  setTaskPanelWidth(taskResize.startWidth + (taskResize.startX - event.clientX));
});
function endTaskResize(event) {
  if (!taskResize || event.pointerId !== taskResize.pointerId) return;
  taskResize = null;
  document.body.classList.remove("task-resizing");
  saveTaskPanelWidth();
}
byId("task-resize").addEventListener("pointerup", endTaskResize);
byId("task-resize").addEventListener("pointercancel", endTaskResize);
byId("task-resize").addEventListener("keydown", (event) => {
  const step = event.shiftKey ? 96 : 24;
  let next = null;
  if (event.key === "ArrowLeft") next = (taskPanelWidth || TASK_WIDTH_DEFAULT) + step;
  else if (event.key === "ArrowRight") next = (taskPanelWidth || TASK_WIDTH_DEFAULT) - step;
  else if (event.key === "Home") next = TASK_WIDTH_DEFAULT;
  else if (event.key === "End") next = taskWidthLimit();
  if (next === null) return;
  event.preventDefault();
  setTaskPanelWidth(next);
  saveTaskPanelWidth();
});
window.addEventListener("resize", () => { if (taskPanelWidth) setTaskPanelWidth(taskPanelWidth); });

taskDialog.addEventListener("pointerdown", (event) => {
  taskBackdropPress = event.target === taskDialog;
});
taskDialog.addEventListener("click", (event) => {
  // Only a press and release that both land on the backdrop collapse the panel.
  // Text selections that start inside the panel and end outside do not close it.
  if (event.target === taskDialog && taskBackdropPress) taskDialog.close();
  taskBackdropPress = false;
});

function openNew(parentId = null) {
  const dialog = byId("new-dialog");
  if (dialog.open) return;
  if (newParent !== parentId) byId("new-form").reset();
  newParent = parentId;
  byId("new-title").textContent = parentId ? "New subtask" : "New task";
  byId("new-parent").textContent = parentId ? `This subtask belongs to ${taskRef({ id: parentId })}.` : "Give the agent a clear goal and a way to know it is done.";
  setError("new-error");
  dialog.showModal();
}

function queueSearch() {
  clearTimeout(searchTimer);
  const request = ++searchRequest;
  const query = byId("search-query").value.trim();
  if (!query) {
    replace(byId("search-results"), empty("Search stored context.", "Look for decisions, task briefs, and agent notes."));
    return;
  }
  searchTimer = setTimeout(async () => {
    try {
      const { results } = await api(`/api/search?q=${encodeURIComponent(query)}`);
      if (request !== searchRequest) return;
      const boxes = results.map((hit, index) => {
        const button = taskButton({ id: hit.task_id }, "search-hit", `search-${index}`);
        const text = elt("span");
        text.append(elt("strong", "", hit.title), elt("small", "", hit.text || hit.kind));
        button.append(statusIcon(hit.status), text);
        return button;
      });
      replace(byId("search-results"), ...(boxes.length ? boxes : [empty("No results.", "Try another word from the task history.")]));
    } catch (error) {
      if (request === searchRequest) replace(byId("search-results"), empty("Search failed.", error.message));
    }
  }, 180);
}

function openSearch() {
  const dialog = byId("search-dialog");
  if (!dialog.open) dialog.showModal();
  byId("search-query").focus();
  queueSearch();
}

async function saveAction(event) {
  event.preventDefault();
  if (selectedId === null || selectedVersion === null || sendingAction) return;
  const id = selectedId;
  const action = event.submitter?.value || "comment";
  const body = byId("task-reply").value.trim();
  setError("task-action-error");
  if (action === "comment" && !body) {
    setError("task-action-error", "Enter a comment before sending it.");
    byId("task-reply").focus();
    return;
  }
  if (action === "todo" && selectedStatus === "to_review" && !body) {
    setError("task-action-error", "Add a short comment so the record shows why this leaves review.");
    byId("task-reply").focus();
    return;
  }
  if ((action !== "comment" && reviewChanged) || (body && replyVersion !== null && replyVersion !== selectedVersion)) {
    setError("task-action-error", `The task changed. Check the updated task, then submit again.${body ? " Your draft is still here." : ""}`);
    reviewChanged = false;
    replyVersion = selectedVersion;
    if (body) drafts.set(id, { text: byId("task-reply").value, version: replyVersion });
    return;
  }
  sendingAction = true;
  byId("task-reply").readOnly = true;
  const buttons = [...event.currentTarget.querySelectorAll("button")];
  for (const button of buttons) button.disabled = true;
  try {
    await api(`/api/tasks/${id}/action`, { version: selectedVersion, action, body });
    drafts.delete(id);
    if (selectedId === id) {
      byId("task-reply").value = "";
      replyVersion = null;
      if (action !== "comment") byId("task-dialog").close();
      else await refreshTask(id, false);
    }
    flash({ comment: "Comment added.", todo: "Task moved to TODO.", to_review: "Task moved to To review — it is waiting for you.", blocked: "Task blocked: waiting on external.", done: "Task approved and marked done." }[action]);
  } catch (error) {
    if (selectedId === id) {
      setError("task-action-error", error.status === 409 ? "The task changed. Check the updated task, then submit again. Your draft is still here." : error.message);
      if (error.status === 409) {
        await refreshTask(id, false);
        if (selectedId === id) {
          replyVersion = selectedVersion;
          if (body) drafts.set(id, { text: byId("task-reply").value, version: replyVersion });
        }
      }
    }
  } finally {
    sendingAction = false;
    byId("task-reply").readOnly = false;
    for (const button of buttons) button.disabled = false;
    await refreshBoard();
  }
}

async function createTask(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  if (submit.disabled) return;
  const fields = new FormData(form);
  const data = { title: fields.get("title").trim(), description: fields.get("description").trim(), priority: fields.get("priority") };
  const tags = [...new Set((fields.get("tags") || "").split(",").map(normalizeTag).filter(Boolean))].slice(0, 6);
  if (tags.length) data.tags = tags;
  if (newParent) data.parent_id = newParent;
  if (!data.title) {
    setError("new-error", "Enter a title.");
    return;
  }
  const links = [];
  for (const kind of ["jira", "mr", "confluence"]) {
    const url = (fields.get(`${kind}_url`) || "").trim();
    if (!url) continue;
    if (!/^https:\/\/\S+$/.test(url)) {
      setError("new-error", "Context links must be HTTPS URLs.");
      return;
    }
    links.push({ kind, url });
  }
  if (links.length) data.links = links;
  setError("new-error");
  submit.disabled = true;
  try {
    const { task, intake_guidance: intakeGuidance } = await api("/api/tasks", data);
    form.reset();
    byId("new-dialog").close();
    await refreshBoard();
    if (data.parent_id && selectedId === data.parent_id) await refreshTask(selectedId, false);
    else openTask(task.id);
    showIntakeGuidance(intakeGuidance);
    flash(`${taskRef(task)} added to TODO.`);
  } catch (error) {
    setError("new-error", error.message);
  } finally {
    submit.disabled = false;
  }
}

function showIntakeGuidance(text) {
  // Show the server's exact next-step message until the user dismisses it or closes the task panel.
  byId("intake-notice-text").textContent = text || "";
  byId("intake-notice").hidden = !text;
}

function openLinkDialog() {
  if (selectedId === null) return;
  const dialog = byId("link-dialog");
  if (dialog.open) return;
  linkTaskId = selectedId;
  byId("link-form").reset();
  setError("link-error");
  dialog.showModal();
}

async function addLink(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  if (submit.disabled || linkTaskId === null) return;
  const taskId = linkTaskId;
  const fields = new FormData(form);
  const data = { kind: fields.get("kind"), url: (fields.get("url") || "").trim() };
  if (!/^https:\/\/\S+$/.test(data.url)) {
    setError("link-error", "Use an HTTPS link, e.g. https://…");
    return;
  }
  setError("link-error");
  submit.disabled = true;
  try {
    await api(`/api/tasks/${taskId}/links`, data);
    form.reset();
    byId("link-dialog").close();
    flash("Link added.");
    await refreshTask(taskId, false);
    await refreshBoard();
  } catch (error) {
    setError("link-error", error.message);
  } finally {
    submit.disabled = false;
  }
}

function openMoveDialog(move, target) {
  moveTask = { ...move, target };
  const info = byId("move-info");
  info.replaceChildren();
  info.append(
    elt("strong", "", `${taskRef({ id: move.id })} · ${move.title}`),
    document.createTextNode(" — "),
    elt("span", "pill", moveTitles[move.status]),
    document.createTextNode(" → "),
    elt("span", "pill", moveTitles[target]),
  );
  const required = (move.status === "to_review" && target === "todo") || (move.status === "todo" && target === "done");
  byId("move-comment-label").textContent = required ? "Add a comment (required)" : "Add a comment (optional)";
  byId("move-hint").hidden = !(move.status === "to_review" ? target === "todo" : target === "done" && move.status === "todo");
  byId("move-comment").value = "";
  byId("move-submit").textContent = target === "done" ? (move.status === "todo" ? "Mark done" : "Approve done") : `Move to ${moveTitles[target]}`;
  setError("move-error");
  byId("move-dialog").showModal();
  (required ? byId("move-comment") : byId("move-submit")).focus({ preventScroll: true });
}

async function submitMove() {
  if (!moveTask || moveBusy) return;
  const move = moveTask;
  const body = byId("move-comment").value.trim();
  if (move.target === "todo" && move.status === "to_review" && !body) {
    setError("move-error", "Add a short comment so the record shows why this leaves review.");
    byId("move-comment").focus();
    return;
  }
  if (move.target === "done" && move.status === "todo" && !body) {
    setError("move-error", "Add a short comment so the record shows why this is done.");
    byId("move-comment").focus();
    return;
  }
  moveBusy = true;
  byId("move-submit").disabled = true;
  try {
    await api(`/api/tasks/${move.id}/action`, { version: move.version, action: move.target, body });
    moveTask = null;
    byId("move-dialog").close();
    flash({
      todo: `${taskRef({ id: move.id })} moved to TODO.`,
      to_review: `${taskRef({ id: move.id })} moved to To review — it is waiting for you.`,
      blocked: `${taskRef({ id: move.id })} blocked: waiting on external.`,
      done: `${taskRef({ id: move.id })} approved and marked done.`,
    }[move.target]);
    await refreshBoard();
    if (selectedId === move.id) await refreshTask(move.id, false);
  } catch (error) {
    if (error.status === 409) {
      setError("move-error", "The task changed after you picked it up. Close this dialog and drag it again — the move is not retried automatically.");
    } else {
      byId("move-submit").disabled = false;
      setError("move-error", error.message);
    }
  } finally {
    moveBusy = false;
  }
}

async function toggleWorker() {
  if (board?.worker?.mode !== "demo" || changingWorker) return;
  const enabled = !board.worker.enabled;
  changingWorker = true;
  showWorker();
  try {
    const { worker } = await api("/api/worker", { enabled });
    board.worker = worker;
    flash(enabled ? "Demo resumed." : "Demo paused.");
  } catch (error) {
    flash(error.message);
  } finally {
    changingWorker = false;
    showWorker();
    await refreshBoard();
  }
}

window.addEventListener("hashchange", setRoute);
byId("priority-filter").addEventListener("change", () => render(true));
byId("subtask-toggle").addEventListener("click", () => {
  hideSubtasks = !hideSubtasks;
  storeFlag("hideSubtasks", hideSubtasks);
  render(true);
});
byId("done-toggle").addEventListener("click", () => {
  showDone = true;
  storeFlag("showDone", true);
  render(true);
});
byId("board-tag-filter").addEventListener("click", (event) => {
  const clear = event.target.closest("[data-tag-clear]");
  if (clear) {
    tagFilter.clear();
    storePreference("tagFilter", "[]");
    render(true);
    return;
  }
  const chip = event.target.closest("[data-tag-filter]");
  if (chip) setTagFilter(chip.dataset.tagFilter, !tagFilter.has(chip.dataset.tagFilter));
});
byId("task-detail").addEventListener("click", (event) => {
  const remove = event.target.closest("[data-remove-tag]");
  if (remove && selectedId !== null) {
    // Edit from the task the panel loaded, so archived tasks outside board.tasks work too.
    if (selectedTask) saveTags(selectedTask, (selectedTask.tags || []).filter((tag) => tag !== remove.dataset.removeTag));
    return;
  }
  if (event.target.closest("[data-tag-add]") && selectedId !== null) {
    const task = selectedTask;
    const input = byId("task-detail").querySelector("[data-tag-input]");
    const tag = normalizeTag(input?.value || "");
    if (task && tag) {
      if ((task.tags || []).includes(tag)) setTagError(`Tag ${tag} is already on this task.`);
      else {
        setTagError("");
        if (input) input.value = "";
        saveTags(task, [...(task.tags || []), tag]);
      }
    }
  }
});
byId("task-detail").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || !event.target.matches?.("[data-tag-input]")) return;
  event.preventDefault();
  byId("task-detail").querySelector("[data-tag-add]")?.click();
});
byId("search-query").addEventListener("input", queueSearch);
byId("new-form").addEventListener("submit", createTask);
byId("link-form").addEventListener("submit", addLink);
byId("move-form").addEventListener("submit", (event) => {
  event.preventDefault();
  submitMove();
});
byId("move-dialog").addEventListener("close", () => {
  moveTask = null;
  moveBusy = false;
  byId("move-submit").disabled = false;
  byId("move-comment").value = "";
  setError("move-error");
  render(true);
});
// Enter sends a TODO move from the comment box; Shift+Enter keeps a newline. Other moves
// keep the default so a stray Enter cannot approve a task as Done.
byId("move-comment").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  if (!moveTask || moveTask.target !== "todo") return;
  event.preventDefault();
  byId("move-form").requestSubmit();
});
byId("intake-dismiss").addEventListener("click", () => showIntakeGuidance(""));
byId("link-dialog").addEventListener("close", () => {
  linkTaskId = null;
});
byId("task-action-form").addEventListener("submit", saveAction);
byId("task-reply").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || !event.metaKey || event.altKey || event.ctrlKey || event.shiftKey
      || event.isComposing || event.keyCode === 229 || event.defaultPrevented) return;
  const form = event.currentTarget.form;
  // Never pick a status change, even if it is the visually primary button.
  const comment = form.querySelector('button[type="submit"][name="action"][value="comment"]:enabled');
  if (!comment) return;
  event.preventDefault();
  if (!event.repeat) form.requestSubmit(comment);
});
byId("worker-toggle").addEventListener("click", toggleWorker);
byId("task-notes").addEventListener("click", (event) => {
  const control = event.target.closest("[data-note-open], [data-note-create], [data-note-save], [data-note-reload], [data-note-close]");
  if (!control) return;
  if (control.dataset.noteOpen !== undefined) openNote(control.dataset.noteOpen);
  else if (control.dataset.noteCreate !== undefined) createNoteStart();
  else if (control.dataset.noteSave !== undefined) saveNote();
  else if (control.dataset.noteReload !== undefined) openNote(noteState?.name, true);
  else if (control.dataset.noteClose !== undefined) closeNote();
});
byId("task-notes").addEventListener("input", (event) => {
  if (!event.target.matches?.("[data-note-input]") || !noteState) return;
  noteState.body = event.target.value;
  noteDirty = true;
  const meta = byId("task-notes").querySelector("[data-note-meta]");
  if (meta) {
    const bytes = noteBytes(noteState.body);
    meta.textContent = `${bytes} of 16384 bytes (16 KiB limit)`;
    meta.classList.toggle("over", bytes > 16384);
  }
});

const boardColumns = byId("board-columns");
// The Done column's own Hide button is rendered with the column.
boardColumns.addEventListener("click", (event) => {
  if (!event.target.closest("[data-done-toggle]")) return;
  showDone = false;
  storeFlag("showDone", false);
  render(true);
});
boardColumns.addEventListener("dragstart", (event) => {
  const card = event.target.closest?.(".board-card");
  const task = card && board?.tasks.find((item) => item.id === Number(card.dataset.task));
  const actions = task
    ? legalActions(task).filter((action) => action !== task.status && action !== "in_progress")
    : [];
  if (!card || !actions.length) {
    event.preventDefault();
    return;
  }
  dragTask = { id: task.id, version: task.version, status: task.status, title: task.title, actions };
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", taskRef(task));
  card.classList.add("is-dragging");
});
boardColumns.addEventListener("dragover", (event) => {
  if (!dragTask) return;
  const column = event.target.closest?.(".board-column");
  const status = column ? column.id.slice("column-".length) : null;
  const ok = Boolean(status && dragTask.actions.includes(status));
  event.dataTransfer.dropEffect = ok ? "move" : "none";
  if (!ok) {
    // Leaving a legal column clears its highlight instead of leaving it stuck on.
    boardColumns.querySelectorAll(".drop-ok").forEach((node) => node.classList.remove("drop-ok"));
    return;
  }
  event.preventDefault();
  for (const other of boardColumns.querySelectorAll(".drop-ok")) if (other !== column) other.classList.remove("drop-ok");
  column.classList.add("drop-ok");
});
boardColumns.addEventListener("drop", (event) => {
  const column = event.target.closest?.(".board-column");
  const status = column ? column.id.slice("column-".length) : null;
  if (!dragTask || !status || !dragTask.actions.includes(status)) return;
  event.preventDefault();
  const move = dragTask;
  dragTask = null;
  openMoveDialog(move, status);
});
boardColumns.addEventListener("dragend", () => {
  boardColumns.querySelectorAll(".drop-ok, .is-dragging").forEach((node) => node.classList.remove("drop-ok", "is-dragging"));
  dragTask = null;
  if (!byId("move-dialog").open) render(true);
});

// Hit-test in floor coordinates so the same areas work at any window size.
const officeStage = byId("office-rooms");

function officePoint(event) {
  const matrix = officeStage.querySelector(".office-world")?.getScreenCTM();
  return matrix && new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
}

function zoneAt(point) {
  if (!point || !board.office_map) return null;
  const inside = ({ x, y, w, h }) => point.x >= x && point.x <= x + w && point.y >= y && point.y <= y + h;
  if (inside(board.office_map.owner_office)) return null;
  // The review queue is on the open office floor, but is its own drop target.
  return board.office_map.hit_test_order.find((status) => inside(board.office_map.zones[status])) ?? null;
}

officeStage.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || officeDrag) return;
  const bot = event.target.closest?.(".office-bot[data-task]");
  const task = bot && board?.tasks.find((item) => item.id === Number(bot.dataset.task));
  const point = task && officePoint(event);
  if (!point) return;
  const [x, y] = officePosition(task.status, Number(bot.dataset.slot));
  const actions = legalActions(task).filter((action) => action !== task.status && action !== "in_progress" && action in board.office_map.zones);
  officeDrag = {
    bot, move: { id: task.id, version: task.version, status: task.status, title: task.title, actions },
    pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
    offsetX: x - point.x, offsetY: y - point.y, moved: false,
  };
});

window.addEventListener("pointermove", (event) => {
  const drag = officeDrag;
  if (!drag || event.pointerId !== drag.pointerId) return;
  if (!drag.moved) {
    if (Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 7) return;
    if (!drag.bot.isConnected || !drag.move.actions.length) {
      officeDrag = null;
      return;
    }
    officeStage.setPointerCapture(event.pointerId);
    drag.moved = true;
    drag.bot.classList.add("is-dragging");
    document.body.classList.add("office-dragging");
  }
  const point = officePoint(event);
  if (!point) return;
  drag.bot.setAttribute("transform", `translate(${Math.round(point.x + drag.offsetX)} ${Math.round(point.y + drag.offsetY)}) scale(${BOT_SCALE})`);
  const zone = zoneAt(point);
  officeStage.querySelectorAll(".office-zone-outline").forEach((node) => {
    node.classList.toggle("drop-ok", node.dataset.status === zone && drag.move.actions.includes(zone));
  });
});

function finishOfficeDrag(event, cancelled) {
  const drag = officeDrag;
  if (!drag || event.pointerId !== drag.pointerId) return;
  officeDrag = null;
  if (!drag.moved) return; // A plain click or tap opens the task instead.
  document.body.classList.remove("office-dragging");
  const target = cancelled ? null : zoneAt(officePoint(event));
  if (target && drag.move.actions.includes(target)) {
    openMoveDialog(drag.move, target);
  } else if (target && target !== drag.move.status) {
    flash(`${states[target].title} is not a move the server allows from ${states[drag.move.status].title}.`);
  }
  render(true);
}

window.addEventListener("pointerup", (event) => finishOfficeDrag(event, false));
window.addEventListener("pointercancel", (event) => finishOfficeDrag(event, true));
officeStage.addEventListener("lostpointercapture", (event) => {
  if (event.target === officeStage) finishOfficeDrag(event, true);
});
byId("task-reply").addEventListener("input", (event) => {
  if (selectedId === null) return;
  if (!event.target.value) {
    drafts.delete(selectedId);
    replyVersion = null;
    return;
  }
  replyVersion ??= selectedVersion;
  drafts.set(selectedId, { text: event.target.value, version: replyVersion });
});
taskDialog.addEventListener("close", () => {
  if (taskDialog.open) return;
  if (selectedId !== null && taskIdFromUrl() === selectedId) {
    history.replaceState(history.state, "", `${boardPath}${location.search}`);
  }
  showIntakeGuidance("");
  selectedId = null;
  selectedVersion = null;
  selectedTask = null;
  selectedStatus = null;
  selectedNotes = [];
  noteState = null;
  noteDirty = false;
  noteRequest++;
  taskRequest++;
});

document.addEventListener("click", (event) => {
  const control = event.target.closest("button, .office-bot[data-task]");
  if (!control) return;
  const { close, task, copyTaskLink, room, newChild, search } = control.dataset;
  if (close !== undefined) control.closest("dialog").close();
  else if (copyTaskLink) {
    const url = new URL(`${boardPath}#${copyTaskLink}`, location.origin);
    copyText(url.href, "Clipboard unavailable. The task link was not copied.");
  } else if (task) {
    if (byId("search-dialog").open) byId("search-dialog").close();
    openTask(Number(task));
  } else if (room) {
    officeRoom = room;
    render();
  } else if (newChild) openNew(Number(newChild));
  else if (control.hasAttribute("data-new")) openNew();
  else if (control.hasAttribute("data-add-link")) openLinkDialog();
  else if (search !== undefined) openSearch();
});

document.addEventListener("keydown", (event) => {
  const bot = event.target.closest?.(".office-bot[data-task]");
  if (bot && !event.defaultPrevented && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    openTask(Number(bot.dataset.task));
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented || event.repeat || event.isComposing) return;
  if (document.querySelector("dialog[open]") || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
  if (event.key === "/") {
    event.preventDefault();
    openSearch();
  } else if (event.key.toLowerCase() === "n") {
    event.preventDefault();
    openNew();
  } else if (event.key === "Escape" && document.body.classList.contains("sidebar-open")) {
    setSidebar(false, true);
  }
});

const menuToggle = byId("menu-toggle");
const mobileNav = window.matchMedia("(max-width: 760px)");

function setSidebar(open, returnFocus = false) {
  const shown = Boolean(open && mobileNav.matches);
  document.body.classList.toggle("sidebar-open", shown);
  menuToggle.setAttribute("aria-expanded", String(shown));
  menuToggle.setAttribute("aria-label", shown ? "Close navigation" : "Open navigation");
  if (shown) byId("sidebar-close").focus({ preventScroll: true });
  else if (returnFocus && mobileNav.matches) menuToggle.focus({ preventScroll: true });
}

menuToggle.addEventListener("click", () => setSidebar(!document.body.classList.contains("sidebar-open")));
byId("sidebar-close").addEventListener("click", () => setSidebar(false, true));
byId("sidebar-scrim").addEventListener("click", () => setSidebar(false));
byId("sidebar").addEventListener("click", (event) => {
  if (mobileNav.matches && event.target.closest("a, button")) setSidebar(false);
});
document.addEventListener("pointerdown", (event) => {
  if (!mobileNav.matches || !document.body.classList.contains("sidebar-open")) return;
  if (!event.target.closest("#sidebar, #menu-toggle")) setSidebar(false);
});
mobileNav.addEventListener("change", () => setSidebar(false));

setRoute();
refreshBoard();
setInterval(refreshBoard, 3000);
