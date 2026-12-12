"use strict";

const state = {
  activeTab: "overview",
  volumeId: "",
  drives: [],
  dupesOffset: 0,
  similarOffset: 0,
  trashOffset: 0,
  videosOffset: 0,
  imagesOffset: 0,
  historyOffset: 0,
  pollTimer: null,
  jobRunning: false,
  activeJobType: "",
  videoQueueItems: [],
  imageQueueItems: [],
};

const PAGE_SIZE = 40;

function fmtDateTime(epochSec) {
  if (!epochSec) return "—";
  try {
    return new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" }).format(new Date(Number(epochSec) * 1000));
  } catch {
    return new Date(Number(epochSec) * 1000).toLocaleString();
  }
}

function fmtBytes(bytes) {
  let v = Number(bytes || 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (Math.abs(v) >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(i <= 2 ? 0 : 1)} ${units[i]}`;
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function splitPathSpan(fullPath) {
  const s = String(fullPath || "");
  const dotIdx = s.lastIndexOf(".");
  const slashIdx = Math.max(s.lastIndexOf("\\"), s.lastIndexOf("/"));
  if (dotIdx > slashIdx + 1) {
    return `<span class="filename" title="${esc(s)}"><span>${esc(s.slice(0, dotIdx))}</span>${esc(s.slice(dotIdx))}</span>`;
  }
  return `<span class="label-single" title="${esc(s)}">${esc(s)}</span>`;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(el._tid);
  el._tid = setTimeout(() => { el.hidden = true; }, 3800);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function confirmModal(title, message, okLabel = "Proceed") {
  const dlg = document.getElementById("confirm-dialog");
  const okBtn = document.getElementById("confirm-ok-btn");
  document.getElementById("confirm-title").textContent = title;
  document.getElementById("confirm-body").textContent = message;
  okBtn.textContent = okLabel;
  dlg.returnValue = "";
  return new Promise((resolve) => {
    const onOkClick = () => { dlg.returnValue = "confirm"; };
    const onClose = () => {
      const val = dlg.returnValue;
      dlg.returnValue = "";
      okBtn.removeEventListener("click", onOkClick);
      dlg.removeEventListener("close", onClose);
      resolve(val === "confirm");
    };
    okBtn.addEventListener("click", onOkClick);
    dlg.addEventListener("close", onClose);
    dlg.showModal();
  });
}

function renderPager(elId, total, offset, limit, onPage) {
  const el = document.getElementById(elId);
  if (total <= limit) {
    el.innerHTML = total > 0 ? `<span class="muted">Showing ${total} of ${total}</span>` : "";
    return;
  }
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.ceil(total / limit);
  el.innerHTML = `
    <span class="muted">Page ${page} / ${pages} (${total} total)</span>
    <button type="button" class="btn ghost small" ${offset <= 0 ? "disabled" : ""} data-dir="prev">Prev</button>
    <button type="button" class="btn ghost small" ${offset + limit >= total ? "disabled" : ""} data-dir="next">Next</button>
  `;
  el.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextOffset = btn.dataset.dir === "prev" ? Math.max(0, offset - limit) : offset + limit;
      onPage(nextOffset);
    });
  });
}

async function loadDrives() {
  const { drives } = await api("/api/drives");
  state.drives = drives || [];

  // Group drives cleanly on the frontend by physical disk
  const byDisk = new Map();
  for (const d of state.drives) {
    const key = d.physical_disk !== null && d.physical_disk !== undefined ? `disk:${d.physical_disk}` : `other:${d.letter}`;
    if (!byDisk.has(key)) {
      byDisk.set(key, {
        physical_disk: d.physical_disk,
        media_type: d.media_type || "Disk",
        disk_model: d.disk_model || "",
        total_free: 0,
        total_cap: 0,
        items: [],
      });
    }
    const g = byDisk.get(key);
    g.total_free += Number(d.free_bytes || 0);
    g.total_cap += Number(d.total_bytes || 0);
    g.items.push(d);
  }

  const groups = Array.from(byDisk.values()).sort((a, b) => {
    const sa = a.media_type === "SSD" ? 0 : 1;
    const sb = b.media_type === "SSD" ? 0 : 1;
    if (sa !== sb) return sa - sb;
    return (a.physical_disk ?? 999) - (b.physical_disk ?? 999);
  });

  const container = document.getElementById("drive-chips");
  container.innerHTML = groups.map((g) => {
    const isSsd = g.media_type === "SSD";
    const fallbackName = g.physical_disk !== null && g.physical_disk !== undefined ? `Drive ${g.physical_disk}` : "Other";
    const labelText = g.disk_model || fallbackName;
    return `
      <div class="drive-section">
        <div class="drive-sec-head">
          <span class="drive-sec-title" title="${esc(labelText)}">
            <span class="badge ${isSsd ? "ssd" : "hdd"}">${esc(g.media_type)}</span>
            <strong class="label-single">${esc(labelText)}</strong>
          </span>
          <span>${fmtBytes(g.total_free)} / ${fmtBytes(g.total_cap)} free</span>
        </div>
        ${g.items.map((d) => `
          <div class="drive-chip-group">
            <button type="button" class="drive-chip" data-path="${esc(d.path)}"
              title="${esc(d.letter)} ${esc(d.volume_label || "")} — ${fmtBytes(d.free_bytes)} free / ${fmtBytes(d.total_bytes)}">
              <strong>${esc(d.letter)}</strong>
              ${d.volume_label ? `<span class="label-single">${esc(d.volume_label)}</span>` : ""}
              <span class="muted">${fmtBytes(d.free_bytes)}</span>
            </button>
            <button type="button" class="drive-chip-add" data-path="${esc(d.path)}" title="Add ${esc(d.path)} to scan queue">+</button>
          </div>
        `).join("")}
      </div>
    `;
  }).join("");

  container.querySelectorAll(".drive-chip").forEach((b) => {
    b.addEventListener("click", () => {
      document.getElementById("scan-path").value = b.dataset.path;
    });
  });
  container.querySelectorAll(".drive-chip-add").forEach((b) => {
    b.addEventListener("click", () => enqueuePaths([b.dataset.path]));
  });
}

async function loadQueue() {
  const q = await api("/api/queue");
  renderQueue(q);
}

function renderQueue(q) {
  const box = document.getElementById("queue-box");
  const items = q.items || [];
  document.getElementById("scan-shutdown-after").checked = Boolean(q.shutdown_after);

  const sdBanner = document.getElementById("shutdown-banner");
  if (q.shutdown_scheduled) {
    sdBanner.hidden = false;
    document.getElementById("shutdown-msg").textContent = q.shutdown_message || "PC shutdown scheduled.";
  } else {
    sdBanner.hidden = true;
  }

  if (!items.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  document.getElementById("queue-title").textContent = `Scan Queue (${items.length} item${items.length === 1 ? "" : "s"}, ${q.pending_count} pending${q.armed ? " · armed" : ""})`;
  document.getElementById("btn-queue-start").disabled = Boolean(q.job_running && q.armed) || q.pending_count === 0;

  const listEl = document.getElementById("queue-items");
  listEl.innerHTML = items.map((it, idx) => {
    const cls = it.status === "done" ? "ok" : (it.status === "running" ? "" : (it.status === "error" || it.status === "cancelled" ? "danger" : "warn"));
    return `
      <div class="queue-pill">
        <span>${idx + 1}. <strong>${esc(it.path)}</strong></span>
        <span class="badge ${cls}">${esc(it.status)}${it.files_scanned ? ` · ${it.files_scanned}` : ""}</span>
        ${it.status !== "running" ? `<button type="button" class="btn-q-rm" data-id="${esc(it.id)}" aria-label="Remove ${esc(it.path)}">&times;</button>` : ""}
      </div>
    `;
  }).join("");

  listEl.querySelectorAll(".btn-q-rm").forEach((b) => {
    b.addEventListener("click", async () => {
      const res = await api("/api/queue/remove", { method: "POST", body: JSON.stringify({ id: b.dataset.id }) });
      renderQueue(res.queue);
    });
  });
}

async function enqueuePaths(paths) {
  const clean = paths.map((p) => String(p || "").trim()).filter(Boolean);
  if (!clean.length) return showToast("Enter or pick a drive path first.");
  try {
    const res = await api("/api/queue/add", { method: "POST", body: JSON.stringify({ paths: clean }) });
    renderQueue(res.queue);
    if (res.rejected && res.rejected.length) {
      showToast(`Path not found: ${res.rejected.join(", ")}`);
    } else if (res.added && res.added.length) {
      showToast(`Added ${res.added.length} drive(s) to scan queue.`);
    }
  } catch (err) {
    showToast(err.message);
  }
}

async function loadOverview() {
  const q = state.volumeId ? `?volume_id=${encodeURIComponent(state.volumeId)}` : "";
  const data = await api(`/api/overview${q}`);

  document.getElementById("pill-saved").textContent = `Saved: ${fmtBytes(data.total_saved_bytes)}`;
  document.getElementById("pill-quarantine").textContent = `Quarantine: ${fmtBytes(data.quarantine_bytes)}`;

  // Refresh volume selector preserving choice
  const sel = document.getElementById("volume-filter");
  const prev = sel.value;
  sel.innerHTML = `<option value="">All Cataloged Disks (Online + Offline)</option>` +
    data.volumes.map((v) => {
      const mt = v.media_type ? `[${v.media_type}] ` : "";
      const pd = v.physical_disk !== null && v.physical_disk !== undefined ? `Disk ${v.physical_disk} · ` : "";
      return `
        <option value="${esc(v.volume_id)}">
          ${esc(mt)}${esc(v.label)} (${esc(pd)}${esc(v.drive_letter || v.volume_id)}) — ${v.is_online ? "Online" : "Offline"} · ${v.indexed_files} files
        </option>
      `;
    }).join("");
  sel.value = prev;

  const volBox = document.getElementById("volumes-list");
  if (!data.volumes.length) {
    volBox.innerHTML = `<p class="muted">No disks scanned yet. Pick a drive above and click Scan Now.</p>`;
  } else {
    const byPhys = new Map();
    for (const v of data.volumes) {
      const k = v.disk_model || (v.physical_disk !== null && v.physical_disk !== undefined ? `Drive ${v.physical_disk}` : "Other");
      if (!byPhys.has(k)) byPhys.set(k, []);
      byPhys.get(k).push(v);
    }
    volBox.innerHTML = Array.from(byPhys.entries()).map(([diskTitle, vols]) => {
      const mType = vols[0].media_type || "Disk";
      const isSsd = mType === "SSD";
      const totalFree = vols.reduce((acc, v) => acc + Number(v.free_bytes || 0), 0);
      return `
        <div class="disk-sep">
          <span class="badge ${isSsd ? "ssd" : "hdd"}">${esc(mType)}</span>
          <span>${esc(diskTitle)}</span>
          ${totalFree ? `<span class="muted">· ${fmtBytes(totalFree)} free</span>` : ""}
        </div>
        ${vols.map((v) => `
          <div class="list-item">
            <div class="label-single">
              <strong>${esc(v.drive_letter || "")} ${esc(v.label)}</strong>
              <span class="muted">(${esc(v.volume_id)} · ${esc(v.root_path)})</span>
            </div>
            <div>
              <span class="badge ${v.is_online ? "ok" : "offline"}">${v.is_online ? "Online" : "Offline"}</span>
              <span class="muted">${fmtBytes(v.indexed_bytes)}</span>
            </div>
          </div>
        `).join("")}
      `;
    }).join("");
  }

  document.getElementById("categories-list").innerHTML = data.categories.map((c) => `
    <div class="list-item">
      <span><strong>${esc(c.category)}</strong> (${c.cnt.toLocaleString()} files)</span>
      <span>${fmtBytes(c.total_bytes)}</span>
    </div>
  `).join("") || `<p class="muted">No files indexed yet.</p>`;

  document.getElementById("folders-list").innerHTML = data.top_folders.map((f) => `
    <div class="list-item">
      ${splitPathSpan(f.parent_rel || "\\")}
      <span>${fmtBytes(f.total_bytes)} (${f.cnt})</span>
    </div>
  `).join("") || `<p class="muted">No folder stats yet.</p>`;

  document.getElementById("actions-list").innerHTML = data.recent_actions.map((a) => {
    const stateCls = a.status === "restored" ? "ok" : (a.status === "purged" ? "warn" : (a.can_restore ? "" : "offline"));
    const metaLabel = a.status === "restored" ? "restored" : (a.status === "purged" ? "purged" : (a.can_restore ? "restorable" : a.status));
    return `
      <div class="list-item">
        <div style="min-inline-size:0;flex:1">
          ${splitPathSpan(a.source_path)}
          <div class="muted" style="font-size:0.75rem">${esc(fmtDateTime(a.created_at))} · ${esc(a.action_type)}</div>
        </div>
        <div style="display:flex;gap:0.35rem;align-items:center;flex-shrink:0">
          <span class="badge ${stateCls}">${esc(metaLabel)}</span>
          <span class="badge ok">${fmtBytes(a.bytes_saved || a.bytes_before)}</span>
        </div>
      </div>
    `;
  }).join("") || `<p class="muted">No cleanup or encode actions run yet.</p>`;
}

function updatePageCounts() {
  const countChecked = (sel) => Array.from(document.querySelectorAll(sel)).filter((c) => c.checked).length;
  const dBtn = document.getElementById("btn-dupes-clean");
  if (dBtn) dBtn.textContent = `Clean Page Selected (${countChecked(".dupe-cb")})`;
  const sBtn = document.getElementById("btn-similar-clean");
  if (sBtn) sBtn.textContent = `Clean Page Selected (${countChecked(".sim-cb")})`;
  const tBtn = document.getElementById("btn-trash-clean");
  if (tBtn) tBtn.textContent = `Clean Page Selected (${countChecked(".trash-cb")})`;
  const hBtn = document.getElementById("btn-history-restore-selected");
  if (hBtn) hBtn.textContent = `Restore Selected (${countChecked(".hist-cb")})`;
}

async function loadDuplicates() {
  const cross = document.getElementById("dupes-cross").checked ? "1" : "0";
  const hideSys = document.getElementById("dupes-hide-sys").checked ? "1" : "0";
  const params = new URLSearchParams({
    limit: PAGE_SIZE,
    offset: state.dupesOffset,
    cross_drive: cross,
    hide_sys: hideSys,
  });
  if (state.volumeId) params.set("volume_id", state.volumeId);

  const data = await api(`/api/duplicates?${params}`);
  document.getElementById("dupes-summary").textContent =
    `${data.total_groups} exact duplicate groups · Recoverable: ${fmtBytes(data.total_wasted_bytes)}` +
    (data.hide_system_libs ? " · System/SDK libraries hidden" : "");

  const box = document.getElementById("dupes-container");
  if (!data.groups.length) {
    box.innerHTML = `<div class="panel-card"><p class="muted">No exact duplicates found for the current filter.</p></div>`;
    renderPager("dupes-pager", 0, 0, PAGE_SIZE, () => {});
    updatePageCounts();
    return;
  }

  box.innerHTML = data.groups.map((g, idx) => {
    const keeper = g.items.find((i) => i.recommended_action === "keep") || g.items[0];
    const deferCls = idx >= 6 ? "deferred-row" : "";
    const folderLabel = g.suggested_whitelist_folder || "";
    return `
      <div class="group-card ${deferCls}" data-keeper-id="${keeper.id}">
        <div class="group-head">
          <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap">
            <strong>${fmtBytes(g.file_size)} × ${g.count} copies</strong>
            <span class="badge warn">Recoverable: ${fmtBytes(g.wasted_bytes)}</span>
          </div>
          <div class="group-head-actions">
            <button type="button" class="btn ghost small btn-wl-hash" data-hash="${esc(g.full_hash)}"
              title="Skip this exact duplicate group in future views">Whitelist Block</button>
            ${folderLabel ? `<button type="button" class="btn ghost small btn-wl-folder" data-folder="${esc(folderLabel)}"
              title="Ignore all files inside ${esc(folderLabel)}">Whitelist Folder</button>` : ""}
          </div>
        </div>
        <div class="group-items">
          ${g.items.map((it) => {
            const isKeep = it.recommended_action === "keep";
            return `
              <label class="group-row">
                <input type="checkbox" class="dupe-cb" value="${it.id}"
                  data-recommended="${isKeep ? "0" : "1"}"
                  data-keeper="${keeper.id}"
                  ${!it.is_online ? "disabled" : ""}>
                <span class="badge ${isKeep ? "ok" : "danger"}">${isKeep ? "KEEP" : "DUPE"}</span>
                ${splitPathSpan(it.full_path)}
                <span class="badge ${it.is_online ? "" : "offline"}">${esc(it.volume_label)} ${it.is_online ? "" : "(Offline)"}</span>
              </label>
            `;
          }).join("")}
        </div>
      </div>
    `;
  }).join("");

  box.querySelectorAll(".dupe-cb").forEach((c) => c.addEventListener("change", updatePageCounts));
  box.querySelectorAll(".btn-wl-hash").forEach((b) => {
    b.addEventListener("click", async () => {
      await api("/api/whitelist/add", { method: "POST", body: JSON.stringify({ full_hash: b.dataset.hash }) });
      showToast("Duplicate block whitelisted.");
      loadDuplicates();
    });
  });
  box.querySelectorAll(".btn-wl-folder").forEach((b) => {
    b.addEventListener("click", async () => {
      const folder = window.prompt("Whitelist folder path (all files under this folder will be skipped):", b.dataset.folder);
      if (!folder || !folder.trim()) return;
      await api("/api/whitelist/add", { method: "POST", body: JSON.stringify({ folder_path: folder.trim() }) });
      showToast(`Whitelisted folder: ${folder.trim()}`);
      loadDuplicates();
    });
  });

  updatePageCounts();
  renderPager("dupes-pager", data.total_groups, state.dupesOffset, PAGE_SIZE, (next) => {
    state.dupesOffset = next;
    loadDuplicates();
  });
}

async function loadSimilar() {
  const hideSys = document.getElementById("dupes-hide-sys").checked ? "1" : "0";
  const params = new URLSearchParams({ limit: PAGE_SIZE, offset: state.similarOffset, hide_sys: hideSys });
  if (state.volumeId) params.set("volume_id", state.volumeId);
  const data = await api(`/api/similar?${params}`);
  document.getElementById("similar-summary").textContent =
    `${data.total_groups} version/name families · Older versions total: ${fmtBytes(data.total_reclaimable_bytes)}`;

  const box = document.getElementById("similar-container");
  if (!data.groups.length) {
    box.innerHTML = `<div class="panel-card"><p class="muted">No superseded versions or similar filename families found.</p></div>`;
    renderPager("similar-pager", 0, 0, PAGE_SIZE, () => {});
    updatePageCounts();
    return;
  }

  box.innerHTML = data.groups.map((g, idx) => `
    <div class="group-card ${idx >= 6 ? "deferred-row" : ""}">
      <div class="group-head">
        <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap">
          <strong>${esc(g.family_name)}${esc(g.ext)} ${g.variant ? `[${esc(g.variant)}]` : ""}</strong>
          <span class="badge warn">Older copies: ${fmtBytes(g.reclaimable_bytes)}</span>
        </div>
        <div class="group-head-actions">
          <button type="button" class="btn ghost small btn-wl-sim" data-key="${esc(g.family_key)}">Whitelist Block</button>
          ${g.suggested_whitelist_folder ? `<button type="button" class="btn ghost small btn-wl-sim-folder" data-folder="${esc(g.suggested_whitelist_folder)}">Whitelist Folder</button>` : ""}
        </div>
      </div>
      <div class="group-items">
        ${g.items.map((it) => {
          const isKeep = it.recommended_action === "keep_newest";
          return `
            <label class="group-row">
              <input type="checkbox" class="sim-cb" value="${it.id}" data-old="${isKeep ? "0" : "1"}" ${!it.is_online ? "disabled" : ""}>
              <span class="badge ${isKeep ? "ok" : "warn"}">${isKeep ? "NEWEST" : "OLDER"}</span>
              ${splitPathSpan(it.full_path)}
              <span class="muted">${it.version_str ? `v${esc(it.version_str)} · ` : ""}${fmtBytes(it.size)} · ${esc(it.volume_label)}</span>
            </label>
          `;
        }).join("")}
      </div>
    </div>
  `).join("");

  box.querySelectorAll(".sim-cb").forEach((c) => c.addEventListener("change", updatePageCounts));
  box.querySelectorAll(".btn-wl-sim").forEach((b) => {
    b.addEventListener("click", async () => {
      await api("/api/whitelist/add", { method: "POST", body: JSON.stringify({ similar_key: b.dataset.key }) });
      showToast("Version family whitelisted.");
      loadSimilar();
    });
  });
  box.querySelectorAll(".btn-wl-sim-folder").forEach((b) => {
    b.addEventListener("click", async () => {
      const folder = window.prompt("Whitelist folder path:", b.dataset.folder);
      if (!folder || !folder.trim()) return;
      await api("/api/whitelist/add", { method: "POST", body: JSON.stringify({ folder_path: folder.trim() }) });
      showToast(`Whitelisted folder: ${folder.trim()}`);
      loadSimilar();
    });
  });

  updatePageCounts();
  renderPager("similar-pager", data.total_groups, state.similarOffset, PAGE_SIZE, (next) => {
    state.similarOffset = next;
    loadSimilar();
  });
}

async function loadTrash() {
  const minScore = document.getElementById("trash-min-score").value;
  const params = new URLSearchParams({ min_score: minScore, limit: PAGE_SIZE, offset: state.trashOffset });
  if (state.volumeId) params.set("volume_id", state.volumeId);
  const data = await api(`/api/trash?${params}`);

  document.getElementById("trash-summary").textContent =
    `${data.total_items} items scored ≥ ${minScore} · Total size: ${fmtBytes(data.total_bytes)}`;

  const tbody = document.getElementById("trash-tbody");
  tbody.innerHTML = data.items.map((it, idx) => `
    <tr class="${idx >= 10 ? "deferred-row" : ""}">
      <td><input type="checkbox" class="trash-cb" value="${it.id}" ${!it.is_online ? "disabled" : ""}></td>
      <td><span class="badge ${it.trash_score >= 75 ? "danger" : "warn"}">${it.trash_score}</span></td>
      <td class="size-cell">${fmtBytes(it.size)}</td>
      <td>${splitPathSpan(it.full_path)}</td>
      <td><div class="reason-list">${it.reasons.map((r) => `<span class="badge">${esc(r)}</span>`).join("")}</div></td>
      <td><span class="badge ${it.is_online ? "" : "offline"}" title="${esc(it.volume_label)}">${esc(it.volume_label)}</span></td>
    </tr>
  `).join("") || `<tr><td colspan="6" class="muted">No trash candidates at this threshold.</td></tr>`;

  renderPager("trash-pager", data.total_items, state.trashOffset, PAGE_SIZE, (next) => {
    state.trashOffset = next;
    loadTrash();
  });
  tbody.querySelectorAll(".trash-cb").forEach((c) => c.addEventListener("change", updatePageCounts));
  updatePageCounts();
}

const ICON_OPEN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"></polygon></svg>`;
const ICON_BROWSE = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"></path></svg>`;

function bindFileActionButtons(rootEl) {
  rootEl.querySelectorAll(".btn-file-open").forEach((b) => {
    b.addEventListener("click", async () => {
      try {
        await api("/api/files/open", { method: "POST", body: JSON.stringify({ file_id: Number(b.dataset.id) }) });
      } catch (err) {
        showToast(err.message);
      }
    });
  });
  rootEl.querySelectorAll(".btn-file-browse").forEach((b) => {
    b.addEventListener("click", async () => {
      try {
        await api("/api/files/reveal", { method: "POST", body: JSON.stringify({ file_id: Number(b.dataset.id) }) });
      } catch (err) {
        showToast(err.message);
      }
    });
  });
}

async function loadVideos() {
  const params = new URLSearchParams({ status: "candidate", limit: PAGE_SIZE, offset: state.videosOffset });
  if (state.volumeId) params.set("volume_id", state.volumeId);
  const data = await api(`/api/videos?${params}`);

  document.getElementById("videos-summary").textContent =
    `${data.total_items} bloated videos (${fmtBytes(data.total_bytes)}) · Est. recoverable: ${fmtBytes(data.total_est_saved_bytes)}`;

  const tbody = document.getElementById("videos-tbody");
  tbody.innerHTML = data.items.map((it, idx) => {
    const m = it.meta || {};
    return `
      <tr class="${idx >= 8 ? "deferred-row" : ""}">
        <td><input type="checkbox" class="vid-cb" value="${it.id}" data-online="${it.is_online ? "1" : "0"}" ${!it.is_online ? "disabled" : ""}></td>
        <td><img class="thumb" src="/api/thumb/${it.id}" loading="lazy" decoding="async" alt=""></td>
        <td>${splitPathSpan(it.full_path)}<div class="row-q-status" data-file-id="${it.id}"></div></td>
        <td>
          <div class="meta-stack">
            <span>${esc(m.video_codec || "?")} · ${m.width || 0}×${m.height || 0}</span>
            <span class="bpp">BPP ${m.bpp || 0}</span>
          </div>
        </td>
        <td class="size-cell">${fmtBytes(it.size)}</td>
        <td class="size-cell"><span class="badge ok">~${fmtBytes(it.est_saved_bytes)}</span></td>
        <td><span class="badge ${it.is_online ? "" : "offline"}" title="${esc(it.volume_label)}">${esc(it.volume_label)}</span></td>
        <td>
          <div class="icon-actions">
            <button type="button" class="icon-btn btn-file-open" data-id="${it.id}" ${!it.is_online ? "disabled" : ""} title="Open video" aria-label="Open video">${ICON_OPEN}</button>
            <button type="button" class="icon-btn btn-file-browse" data-id="${it.id}" ${!it.is_online ? "disabled" : ""} title="Browse in File Explorer" aria-label="Browse in File Explorer">${ICON_BROWSE}</button>
          </div>
        </td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="8" class="muted">No bloated videos waiting. Scan with "Inspect images &amp; videos" enabled.</td></tr>`;

  bindFileActionButtons(tbody);
  syncMediaRowStates(VIDEO_QUEUE_OPTS);
  renderPager("videos-pager", data.total_items, state.videosOffset, PAGE_SIZE, (next) => {
    state.videosOffset = next;
    loadVideos();
  });
}

async function loadImages() {
  const params = new URLSearchParams({ status: "candidate", limit: PAGE_SIZE, offset: state.imagesOffset });
  if (state.volumeId) params.set("volume_id", state.volumeId);
  const data = await api(`/api/images?${params}`);

  document.getElementById("images-summary").textContent =
    `${data.total_items} bloated images (${fmtBytes(data.total_bytes)}) · Est. recoverable: ${fmtBytes(data.total_est_saved_bytes)}`;

  const tbody = document.getElementById("images-tbody");
  tbody.innerHTML = data.items.map((it, idx) => {
    const m = it.meta || {};
    return `
      <tr class="${idx >= 8 ? "deferred-row" : ""}">
        <td><input type="checkbox" class="img-cb" value="${it.id}" data-online="${it.is_online ? "1" : "0"}" ${!it.is_online ? "disabled" : ""}></td>
        <td><img class="thumb" src="/api/thumb/${it.id}" loading="lazy" decoding="async" alt=""></td>
        <td>${splitPathSpan(it.full_path)}<div class="row-q-status" data-file-id="${it.id}"></div></td>
        <td>
          <div class="meta-stack">
            <span>${esc(m.format || it.ext)} · ${m.width || 0}×${m.height || 0}</span>
            <span class="bpp">BPP ${m.bpp || 0}</span>
          </div>
        </td>
        <td class="size-cell">${fmtBytes(it.size)}</td>
        <td class="size-cell"><span class="badge ok">~${fmtBytes(it.est_saved_bytes)}</span></td>
        <td><span class="badge ${it.is_online ? "" : "offline"}" title="${esc(it.volume_label)}">${esc(it.volume_label)}</span></td>
        <td>
          <div class="icon-actions">
            <button type="button" class="icon-btn btn-file-open" data-id="${it.id}" ${!it.is_online ? "disabled" : ""} title="Open image" aria-label="Open image">${ICON_OPEN}</button>
            <button type="button" class="icon-btn btn-file-browse" data-id="${it.id}" ${!it.is_online ? "disabled" : ""} title="Browse in File Explorer" aria-label="Browse in File Explorer">${ICON_BROWSE}</button>
          </div>
        </td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="8" class="muted">No bloated images waiting.</td></tr>`;

  bindFileActionButtons(tbody);
  syncMediaRowStates(IMAGE_QUEUE_OPTS);
  renderPager("images-pager", data.total_items, state.imagesOffset, PAGE_SIZE, (next) => {
    state.imagesOffset = next;
    loadImages();
  });
}

const VIDEO_QUEUE_OPTS = {
  stateKey: "videoQueueItems",
  boxId: "vid-queue-box",
  titleId: "vid-queue-title",
  itemsId: "vid-queue-items",
  tbodyId: "videos-tbody",
  cbClass: "vid-cb",
  label: "Video Encode Queue",
  queueUrl: "/api/videos/queue",
  removeUrl: "/api/videos/queue/remove",
  clearUrl: "/api/videos/queue/clear",
  formatSettings: (s) => `${s.encoder || ""} · ${s.profile || ""} · .${s.container || ""}`,
};

const IMAGE_QUEUE_OPTS = {
  stateKey: "imageQueueItems",
  boxId: "img-queue-box",
  titleId: "img-queue-title",
  itemsId: "img-queue-items",
  tbodyId: "images-tbody",
  cbClass: "img-cb",
  label: "Image Compress Queue",
  queueUrl: "/api/images/queue",
  removeUrl: "/api/images/queue/remove",
  clearUrl: "/api/images/queue/clear",
  formatSettings: (s) => `${String(s.format || "auto").toUpperCase()} · ${s.profile || ""}`,
};

function queueBadgeClass(status) {
  if (status === "done") return "ok";
  if (status === "running") return "";
  if (status === "error" || status === "cancelled") return "danger";
  return "warn";
}

function syncMediaRowStates(opts) {
  const byFileId = new Map();
  for (const it of state[opts.stateKey] || []) {
    byFileId.set(Number(it.file_id), it);
  }
  const tbody = document.getElementById(opts.tbodyId);
  if (!tbody) return;
  tbody.querySelectorAll(`.${opts.cbClass}`).forEach((cb) => {
    const qItem = byFileId.get(Number(cb.value));
    const isOffline = cb.dataset.online === "0";
    const isActive = Boolean(qItem && (qItem.status === "pending" || qItem.status === "running"));
    cb.disabled = isOffline || isActive;
    if (isActive) cb.checked = false;
  });
  tbody.querySelectorAll(".row-q-status").forEach((el) => {
    const qItem = byFileId.get(Number(el.dataset.fileId));
    if (!qItem) {
      el.innerHTML = "";
      return;
    }
    const cls = queueBadgeClass(qItem.status);
    const cfg = opts.formatSettings(qItem.settings || {});
    const txt = qItem.status === "pending"
      ? `Queued: ${cfg}`
      : (qItem.status === "running"
        ? `Processing: ${cfg}`
        : `${qItem.message || qItem.status}${qItem.bytes_saved > 0 ? ` · Saved ${fmtBytes(qItem.bytes_saved)}` : ""}`);
    el.innerHTML = `<span class="badge ${cls}">${esc(txt)}</span>`;
  });
}

function renderMediaQueue(q, opts) {
  const items = q.items || [];
  state[opts.stateKey] = items;
  const box = document.getElementById(opts.boxId);
  if (!items.length) {
    box.hidden = true;
    syncMediaRowStates(opts);
    return;
  }
  box.hidden = false;
  document.getElementById(opts.titleId).textContent =
    `${opts.label} (${items.length} item${items.length === 1 ? "" : "s"}, ${q.pending_count || 0} pending)`;

  const listEl = document.getElementById(opts.itemsId);
  listEl.innerHTML = items.map((it, idx) => {
    const cls = queueBadgeClass(it.status);
    const cfg = opts.formatSettings(it.settings || {});
    const savedTxt = it.bytes_saved > 0 ? ` · -${fmtBytes(it.bytes_saved)}` : "";
    return `
      <div class="queue-pill">
        <span>${idx + 1}. <strong>${esc(it.filename)}</strong></span>
        <span class="queue-meta">${esc(cfg)}</span>
        <span class="badge ${cls}" title="${esc(it.message || it.status)}">${esc(it.status)}${savedTxt}</span>
        ${it.status !== "running" ? `<button type="button" class="btn-q-rm" data-id="${esc(it.id)}" aria-label="Remove ${esc(it.filename)}">&times;</button>` : ""}
      </div>
    `;
  }).join("");

  listEl.querySelectorAll(".btn-q-rm").forEach((b) => {
    b.addEventListener("click", async () => {
      const res = await api(opts.removeUrl, { method: "POST", body: JSON.stringify({ id: b.dataset.id }) });
      renderMediaQueue(res.queue, opts);
    });
  });

  syncMediaRowStates(opts);
}

async function loadVideoQueue() {
  const q = await api(VIDEO_QUEUE_OPTS.queueUrl);
  renderMediaQueue(q, VIDEO_QUEUE_OPTS);
}

async function loadImageQueue() {
  const q = await api(IMAGE_QUEUE_OPTS.queueUrl);
  renderMediaQueue(q, IMAGE_QUEUE_OPTS);
}

async function loadQuarantineAndSettings() {
  const [settings, qData] = await Promise.all([api("/api/settings"), api("/api/quarantine")]);
  document.getElementById("set-safety-mode").value = settings.safety_mode;
  document.getElementById("set-buffer-gb").value = settings.quarantine_buffer_gb;
  document.getElementById("set-staging-dir").value = settings.staging_dir || "";
  document.getElementById("set-protected").value = (settings.protected_paths || []).join("\n");
  document.getElementById("set-priority").value = (settings.priority_keep_paths || []).join("\n");
  document.getElementById("set-whitelisted-paths").value = (settings.whitelisted_paths || []).join("\n");
  document.getElementById("set-hide-sys-libs").checked = settings.hide_system_libraries !== false;
  document.getElementById("dupes-hide-sys").checked = settings.hide_system_libraries !== false;
  document.getElementById("whitelist-summary").textContent =
    `Whitelisted: ${(settings.whitelisted_hashes || []).length} exact group(s), ${(settings.whitelisted_similar_keys || []).length} version family(s), ${(settings.whitelisted_paths || []).length} folder(s)`;
  document.getElementById("set-min-dup-bytes").value = String(settings.min_duplicate_bytes || 1024);
  document.getElementById("set-multithread-hash").checked = Boolean(settings.multithread_hashing);
  document.getElementById("set-hash-threads").value = settings.hash_threads || 4;
  document.getElementById("set-parallel-disks").checked = Boolean(settings.parallel_physical_disks);
  document.getElementById("set-debug-logs").checked = settings.debug_logs !== false;

  document.getElementById("scan-multithread-hash").checked = Boolean(settings.multithread_hashing);
  document.getElementById("scan-parallel-disks").checked = Boolean(settings.parallel_physical_disks);

  document.getElementById("vid-encoder").value = settings.video_encoder;
  document.getElementById("vid-profile").value = settings.video_profile;
  document.getElementById("vid-container").value = settings.video_container;
  document.getElementById("img-profile").value = settings.image_profile;

  document.getElementById("quarantine-summary").textContent =
    `${qData.total_items} quarantined files using ${fmtBytes(qData.total_bytes)}`;

  document.getElementById("quarantine-list").innerHTML = qData.items.map((it) => `
    <div class="list-item">
      ${splitPathSpan(it.restore_target)}
      <div style="display:flex;gap:0.45rem;align-items:center">
        <span class="muted">${fmtBytes(it.size)}</span>
        <button type="button" class="btn ghost small btn-restore-q"
          data-q="${esc(it.q_path)}" data-r="${esc(it.restore_target)}">Restore</button>
      </div>
    </div>
  `).join("") || `<p class="muted">Quarantine is empty.</p>`;

  document.querySelectorAll(".btn-restore-q").forEach((b) => {
    b.addEventListener("click", async () => {
      const res = await api("/api/quarantine/restore", {
        method: "POST",
        body: JSON.stringify({ items: [{ q_path: b.dataset.q, restore_target: b.dataset.r }] }),
      });
      if (res.errors && res.errors.length) {
        showToast(`Restore warning: ${res.errors[0]}`);
      } else {
        showToast("File restored from quarantine.");
      }
      loadQuarantineAndSettings();
      loadOverview();
    });
  });
}

function describeActionType(atype) {
  const labels = {
    cleanup_quarantine: { text: "Quarantined", cls: "warn" },
    quarantine: { text: "Quarantined", cls: "warn" },
    cleanup_delete: { text: "Deleted", cls: "danger" },
    cleanup_quarantine_strict_delete: { text: "Strict Deleted", cls: "danger" },
    cleanup_delete_strict_delete: { text: "Strict Deleted", cls: "danger" },
    encode_video: { text: "Video Encoded", cls: "" },
    encode_video_strict_delete: { text: "Video Encoded (Strict)", cls: "" },
    encode_image: { text: "Image Compressed", cls: "" },
    encode_image_strict_delete: { text: "Image Compressed (Strict)", cls: "" },
    hardlink: { text: "NTFS Hardlink", cls: "ok" },
    restore_quarantine: { text: "Restored File", cls: "ok" },
    restore_encode: { text: "Reverted Encode", cls: "ok" },
    restore_hardlink: { text: "Unlinked Copy", cls: "ok" },
    quarantine_purge: { text: "Rolling Purge", cls: "offline" },
    quarantine_flush: { text: "Quarantine Flushed", cls: "offline" },
  };
  return labels[atype] || { text: atype, cls: "offline" };
}

function describeHistoryState(item) {
  const map = {
    in_quarantine: { text: "In Quarantine", cls: "warn" },
    encoded_revertible: { text: "Revertible", cls: "" },
    hardlink_active: { text: "Hardlink Active", cls: "ok" },
    restored: { text: "Restored", cls: "ok" },
    purged: { text: "Purged", cls: "offline" },
    strict_deleted: { text: "Permanent Delete", cls: "danger" },
    volume_offline: { text: "Drive Offline", cls: "offline" },
    backup_missing: { text: "Backup Missing", cls: "offline" },
    already_unlinked: { text: "Already Unlinked", cls: "offline" },
    restore_record: { text: "Restore Log", cls: "ok" },
    purge_record: { text: "Purge Log", cls: "offline" },
  };
  return map[item.state_label] || { text: item.status || "done", cls: "offline" };
}

async function restoreHistoryIds(actionIds, summaryLabel = "") {
  if (!actionIds.length) {
    showToast("Select at least one restorable entry.");
    return;
  }
  const msg = summaryLabel || `Undo/restore ${actionIds.length} selected change(s)? Encoded replacements will be swapped back with their originals from quarantine.`;
  const ok = await confirmModal("Restore / Undo Changes?", msg, "Restore");
  if (!ok) return;

  let res = await api("/api/history/restore", {
    method: "POST",
    body: JSON.stringify({ action_ids: actionIds, remove_encoded: true, conflict_mode: "error" }),
  });

  if (res.errors && res.errors.some((e) => e.includes("already exists"))) {
    const renameOk = await confirmModal(
      "Destination Already Exists",
      `${res.errors[0]}\nRestore conflicting file(s) with a "(restored N)" suffix instead?`,
      "Restore with Rename"
    );
    if (renameOk) {
      const failedIds = (res.results || []).filter((r) => !r.ok).map((r) => r.action_id);
      res = await api("/api/history/restore", {
        method: "POST",
        body: JSON.stringify({ action_ids: failedIds, remove_encoded: true, conflict_mode: "rename" }),
      });
    }
  }

  if (res.errors && res.errors.length) {
    showToast(`Restored ${res.restored || 0}; error: ${res.errors[0]}`);
  } else {
    showToast(`Restored ${res.restored} change(s) successfully.`);
  }
  loadHistory();
  loadOverview();
}

async function loadHistory() {
  const params = new URLSearchParams({
    limit: PAGE_SIZE,
    offset: state.historyOffset,
  });
  if (state.volumeId) params.set("volume_id", state.volumeId);
  const actionType = document.getElementById("history-action-filter").value;
  const statusFilter = document.getElementById("history-status-filter").value;
  const search = document.getElementById("history-search").value.trim();
  if (actionType) params.set("action_type", actionType);
  if (statusFilter) params.set("status", statusFilter);
  if (search) params.set("q", search);

  const data = await api(`/api/history?${params}`);
  const s = data.summary || {};
  document.getElementById("history-summary").textContent =
    `${data.total_items} matching log(s) · Total logged: ${s.total_actions || 0} · Restorable: ${s.restorable_count || 0} · Restored: ${s.restored_count || 0} · Net saved: ${fmtBytes(s.net_saved_bytes || 0)}`;

  const tbody = document.getElementById("history-tbody");
  if (!data.items.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">No history entries match the current filters.</td></tr>`;
    renderPager("history-pager", 0, 0, PAGE_SIZE, () => {});
    updatePageCounts();
    return;
  }

  tbody.innerHTML = data.items.map((it, idx) => {
    const d = it.parsed_details || {};
    const actBadge = describeActionType(it.action_type);
    const stBadge = describeHistoryState(it);
    const deferCls = idx >= 12 ? "deferred-row" : "";

    let detailLine = "";
    if (d.final_path) {
      const qual = d.ssim ? ` · SSIM ${d.ssim}` : (d.vmaf ? ` · VMAF ${Number(d.vmaf).toFixed(1)}` : "");
      const enc = d.encoder || d.target_format || "";
      detailLine = `<div class="muted" style="font-size:0.76rem">Output (${esc(enc)}${esc(qual)}): ${esc(d.final_path)}</div>`;
    } else if (it.dest_path && it.action_type === "hardlink") {
      detailLine = `<div class="muted" style="font-size:0.76rem">Linked to keeper: ${esc(it.dest_path)}</div>`;
    } else if (it.dest_path && it.action_type.startsWith("restore")) {
      const rem = d.removed_encoded_path ? ` · Removed encoded: ${d.removed_encoded_path}` : "";
      detailLine = `<div class="muted" style="font-size:0.76rem">Restored to: ${esc(it.dest_path)}${esc(rem)}</div>`;
    } else if (it.dest_path) {
      detailLine = `<div class="muted" style="font-size:0.76rem">Backup: ${esc(it.dest_path)}</div>`;
    }

    const sizeTxt = it.bytes_before
      ? `${fmtBytes(it.bytes_before)} &rarr; ${fmtBytes(it.bytes_after)}`
      : (it.bytes_after ? fmtBytes(it.bytes_after) : "—");
    const savedLine = it.bytes_saved > 0
      ? `<span class="bpp">Saved ${fmtBytes(it.bytes_saved)}</span>`
      : "";

    const extraTs = it.restored_at
      ? `<div class="muted" style="font-size:0.74rem">Restored ${esc(fmtDateTime(it.restored_at))}</div>`
      : (it.purged_at ? `<div class="muted" style="font-size:0.74rem">Purged ${esc(fmtDateTime(it.purged_at))}</div>` : "");

    return `
      <tr class="${deferCls}">
        <td><input type="checkbox" class="hist-cb" value="${it.id}" ${it.can_restore ? "" : "disabled"}></td>
        <td><div class="meta-stack"><span>${esc(fmtDateTime(it.created_at))}</span><span class="bpp">${esc(it.drive_letter || "")} ${esc(it.volume_label || it.volume_id || "")}</span></div></td>
        <td><span class="badge ${actBadge.cls}">${esc(actBadge.text)}</span></td>
        <td>${splitPathSpan(it.source_path)}${detailLine}</td>
        <td><div class="meta-stack"><strong>${sizeTxt}</strong>${savedLine}</div></td>
        <td><span class="badge ${stBadge.cls}">${esc(stBadge.text)}</span>${extraTs}</td>
        <td>${it.can_restore ? `<button type="button" class="btn ghost small btn-hist-restore" data-id="${it.id}" data-type="${esc(it.action_type)}">Undo / Restore</button>` : `<span class="muted">—</span>`}</td>
      </tr>
    `;
  }).join("");

  tbody.querySelectorAll(".hist-cb").forEach((cb) => cb.addEventListener("change", updatePageCounts));
  tbody.querySelectorAll(".btn-hist-restore").forEach((btn) => {
    btn.addEventListener("click", () => {
      const aid = Number(btn.dataset.id);
      const atype = btn.dataset.type || "";
      const prompt = atype.startsWith("encode_")
        ? "Restore the original file from quarantine and remove the encoded replacement?"
        : (atype === "hardlink"
          ? "Break this NTFS hardlink and restore an independent file copy?"
          : "Restore this file from quarantine back to its original path?");
      restoreHistoryIds([aid], prompt);
    });
  });

  updatePageCounts();
  renderPager("history-pager", data.total_items, state.historyOffset, PAGE_SIZE, (next) => {
    state.historyOffset = next;
    loadHistory();
  });
}

async function loadDiagnostics() {
  const grid = document.getElementById("diag-grid");
  grid.innerHTML = `<div class="panel-card"><p class="muted">Reading physical disk health &amp; SMART telemetry…</p></div>`;
  try {
    const data = await api("/api/diagnostics");
    document.getElementById("diag-summary").textContent =
      `${data.total_disks} physical disks (${data.ssd_count} SSD, ${data.hdd_count} HDD) · ${data.warning_count} warning(s)`;
    const modePill = document.getElementById("diag-mode-pill");
    modePill.className = `badge ${data.is_admin ? "ok" : "warn"}`;
    modePill.textContent = data.is_admin
      ? "Admin Mode: Full NVMe + SATA/USB SMART"
      : "Standard Mode: Full NVMe SMART + Windows Health (Run as Admin for HDD SMART)";

    if (!data.disks || !data.disks.length) {
      grid.innerHTML = `<div class="panel-card"><p class="muted">No physical disks reported by Windows Storage.</p></div>`;
      return;
    }

    grid.innerHTML = data.disks.map((d) => {
      const s = d.smart || {};
      const isSsd = d.media_type === "SSD";
      const sevCls = d.severity === "danger" ? "sev-danger" : (d.severity === "warn" ? "sev-warn" : "");
      const statusBadge = d.severity === "danger" ? "danger" : (d.severity === "warn" ? "warn" : "ok");
      const statusLabel = d.severity === "ok" ? d.health_status : `${d.health_status} (${d.severity.toUpperCase()})`;

      let lifeBlock = "";
      if (s.remaining_life_pct !== undefined && s.remaining_life_pct !== null) {
        const life = Number(s.remaining_life_pct);
        const lifeCls = life <= 15 ? "danger" : (life <= 35 ? "warn" : "");
        const spareTxt = s.available_spare_pct !== undefined ? `Available Spare: ${s.available_spare_pct}%` : "";
        lifeBlock = `
          <div class="diag-life-wrap">
            <div class="diag-life-meta">
              <strong>Remaining Life: ${life}%</strong>
              <span class="muted">${esc(spareTxt)}</span>
            </div>
            <div class="life-track"><div class="life-fill ${lifeCls}" style="width:${Math.max(2, Math.min(100, life))}%"></div></div>
          </div>
        `;
      }

      const poh = s.power_on_hours !== undefined && s.power_on_hours !== null
        ? `${Number(s.power_on_hours).toLocaleString()} h (${Math.round(s.power_on_hours / 24)} d)`
        : "—";
      const tempTxt = s.temperature_c !== undefined && s.temperature_c !== null
        ? `${s.temperature_c} °C${s.temp_critical_c ? ` / max ${s.temp_critical_c}°C` : ""}`
        : "—";
      const writtenTxt = s.data_written_bytes ? fmtBytes(s.data_written_bytes) : "—";
      const readTxt = s.data_read_bytes ? fmtBytes(s.data_read_bytes) : "—";
      const cyclesTxt = s.power_cycles !== undefined && s.power_cycles !== null
        ? `${Number(s.power_cycles).toLocaleString()}${s.unsafe_shutdowns !== undefined ? ` (${s.unsafe_shutdowns} unsafe)` : ""}`
        : "—";
      const errCount = (s.media_errors || 0) + (s.reallocated_sectors || 0) + (s.pending_sectors || 0) + (s.uncorrectable_sectors || 0) + (s.read_errors || 0) + (s.write_errors || 0);
      const errTxt = d.smart_available ? String(errCount) : (data.is_admin ? "—" : "Admin req.");

      return `
        <div class="diag-card ${sevCls}">
          <div class="diag-head">
            <div class="diag-title">
              <span class="badge ${isSsd ? "ssd" : "hdd"}">${esc(d.media_type)}${d.bus_type ? ` · ${esc(d.bus_type)}` : ""}</span>
              <strong>${esc(d.model)}</strong>
            </div>
            <span class="badge ${statusBadge}">${esc(statusLabel)}</span>
          </div>
          <div class="muted" style="font-size:0.78rem">
            ${fmtBytes(d.size_bytes)} · FW ${esc(d.firmware || "?")} · SN ${esc(d.serial_number || "?")} · State: ${esc(d.operational_status)}
          </div>
          ${lifeBlock}
          <div class="diag-metrics">
            <div class="diag-metric"><span>Temperature</span><strong>${esc(tempTxt)}</strong></div>
            <div class="diag-metric"><span>Power-On Time</span><strong>${esc(poh)}</strong></div>
            <div class="diag-metric"><span>Total Written</span><strong>${esc(writtenTxt)}</strong></div>
            <div class="diag-metric"><span>Total Read</span><strong>${esc(readTxt)}</strong></div>
            <div class="diag-metric"><span>Power Cycles</span><strong>${esc(cyclesTxt)}</strong></div>
            <div class="diag-metric"><span>Media / Bad Sectors</span><strong style="color:${errCount > 0 ? "var(--danger)" : "inherit"}">${esc(errTxt)}</strong></div>
          </div>
          ${d.warnings && d.warnings.length ? `<div class="diag-warnings">${d.warnings.map((w) => `<span class="badge ${statusBadge}">${esc(w)}</span>`).join("")}</div>` : ""}
          <div class="diag-parts">
            <span class="muted" style="font-size:0.78rem">Volumes:</span>
            ${(d.partitions || []).map((p) => `
              <span class="badge ${p.low_space ? "warn" : ""}" title="${fmtBytes(p.free_bytes)} free / ${fmtBytes(p.total_bytes)}">
                ${esc(p.letter)} ${esc(p.label)} (${fmtBytes(p.free_bytes)} free)
              </span>
            `).join("") || `<span class="muted" style="font-size:0.78rem">No mounted letters</span>`}
          </div>
        </div>
      `;
    }).join("");
  } catch (err) {
    grid.innerHTML = `<div class="panel-card"><p class="muted">Diagnostics error: ${esc(err.message)}</p></div>`;
  }
}

function refreshActiveTab() {
  switch (state.activeTab) {
    case "overview": return loadOverview();
    case "duplicates": return loadDuplicates();
    case "similar": return loadSimilar();
    case "trash": return loadTrash();
    case "videos": return loadVideos();
    case "images": return loadImages();
    case "diagnostics": return loadDiagnostics();
    case "history": return loadHistory();
    case "quarantine": return loadQuarantineAndSettings();
  }
}

async function pollJobStatus() {
  const st = await api("/api/jobs/status");
  state.jobRunning = Boolean(st.running);
  state.activeJobType = st.job_type || "";
  const banner = document.getElementById("job-banner");
  const vidBox = document.getElementById("vid-progress-box");
  const imgBox = document.getElementById("img-progress-box");
  const sdBanner = document.getElementById("shutdown-banner");
  if (st.shutdown_scheduled) {
    sdBanner.hidden = false;
    document.getElementById("shutdown-msg").textContent = st.shutdown_message || "PC shutdown scheduled.";
  } else {
    sdBanner.hidden = true;
  }

  if (st.running) {
    const pct = st.percent || 0;
    const itemPct = st.item_percent || 0;
    const savedStr = st.bytes_saved ? ` · Saved ${fmtBytes(st.bytes_saved)}` : "";
    const fileStr = st.filename ? ` [${st.filename} ${itemPct}%]` : "";
    banner.hidden = false;
    document.getElementById("job-title").textContent = `${st.job_type.toUpperCase()} · ${st.phase}`;
    document.getElementById("job-pct").textContent = `${pct}%`;
    document.getElementById("job-fill").style.width = `${pct}%`;
    document.getElementById("job-msg").textContent =
      `${st.message}${fileStr}${savedStr}${st.shutdown_after ? " · Auto-shutdown ON" : ""}`;

    if (st.job_type === "encode_videos") {
      vidBox.hidden = false;
      document.getElementById("vid-prog-title").textContent =
        `Encoding Video ${(st.done || 0) + (st.done < st.total ? 1 : 0)}/${st.total || 1}${st.filename ? ` — ${st.filename}` : ""}`;
      document.getElementById("vid-prog-pct").textContent =
        `Batch ${pct}%` + (st.item_percent ? ` (Current ${itemPct}%)` : "");
      document.getElementById("vid-prog-fill").style.width = `${pct}%`;
      document.getElementById("vid-prog-msg").textContent = `${st.message}${savedStr}`;
    } else {
      vidBox.hidden = true;
    }

    if (st.job_type === "compress_images") {
      imgBox.hidden = false;
      document.getElementById("img-prog-title").textContent =
        `Compressing Image ${(st.done || 0) + (st.done < st.total ? 1 : 0)}/${st.total || 1}`;
      document.getElementById("img-prog-pct").textContent = `${pct}%`;
      document.getElementById("img-prog-fill").style.width = `${pct}%`;
      document.getElementById("img-prog-msg").textContent = `${st.message}${savedStr}`;
    } else {
      imgBox.hidden = true;
    }

    if (st.job_type === "scan_queue" || st.job_type === "scan" || st.queue_pending > 0) {
      loadQueue();
    }
    if (st.job_type === "encode_videos" || st.video_queue_total > 0) {
      loadVideoQueue();
    }
    if (st.job_type === "compress_images" || st.image_queue_total > 0) {
      loadImageQueue();
    }
    if (!state.pollTimer) {
      state.pollTimer = setInterval(pollJobStatus, 600);
    }
  } else {
    vidBox.hidden = true;
    imgBox.hidden = true;
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      banner.hidden = true;
      const savedMsg = st.bytes_saved ? ` (Saved ${fmtBytes(st.bytes_saved)})` : "";
      showToast(st.error ? `Job failed: ${st.error}` : `${st.job_type || "Job"} finished${savedMsg}!`);
      await Promise.all([loadQueue(), loadVideoQueue(), loadImageQueue()]);
      refreshActiveTab();
      loadOverview();
    } else {
      banner.hidden = true;
    }
  }
}

async function runCleanup(selector, mode = "quarantine") {
  const cbs = Array.from(document.querySelectorAll(selector)).filter((c) => c.checked);
  if (!cbs.length) {
    showToast("Select at least one item first.");
    return;
  }
  const ok = await confirmModal(
    mode === "hardlink" ? "Replace with NTFS Hardlinks?" : "Clean Selected Items on Active Page?",
    `Apply "${mode}" ONLY to the ${cbs.length} selected file(s) currently checked on this page?`,
    mode === "hardlink" ? "Create Hardlinks" : "Clean Page Selected"
  );
  if (!ok) return;

  const keeperMap = {};
  cbs.forEach((c) => {
    if (c.dataset.keeper) keeperMap[c.value] = Number(c.dataset.keeper);
  });

  const res = await api("/api/files/cleanup", {
    method: "POST",
    body: JSON.stringify({ file_ids: cbs.map((c) => Number(c.value)), mode, keeper_map: keeperMap }),
  });
  showToast(`Processed ${res.processed} file(s), freed ${fmtBytes(res.freed_bytes)}.`);
  refreshActiveTab();
  loadOverview();
}

function switchTab(target) {
  state.activeTab = target;
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const active = b.dataset.tab === target;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    const active = p.id === `tab-${target}`;
    p.classList.toggle("is-active", active);
    p.classList.toggle("inactive", !active);
  });
  refreshActiveTab();
}

function wireEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.getElementById("btn-overview-history").addEventListener("click", () => switchTab("history"));

  document.getElementById("volume-filter").addEventListener("change", (e) => {
    state.volumeId = e.target.value;
    state.dupesOffset = state.similarOffset = state.trashOffset = state.videosOffset = state.imagesOffset = state.historyOffset = 0;
    refreshActiveTab();
  });

  document.getElementById("scan-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const target_path = document.getElementById("scan-path").value.trim();
    if (!target_path) return;
    try {
      const res = await api("/api/jobs/scan", {
        method: "POST",
        body: JSON.stringify({
          target_path,
          cross_drive: document.getElementById("scan-cross").checked,
          probe_media: document.getElementById("scan-probe").checked,
          shutdown_after: document.getElementById("scan-shutdown-after").checked,
        }),
      });
      if (res.queue) renderQueue(res.queue);
      if (res.queued && !res.started) {
        showToast(`Queued scan for ${target_path} — will start after current job.`);
      }
      pollJobStatus();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btn-add-queue").addEventListener("click", () => {
    enqueuePaths([document.getElementById("scan-path").value.trim()]);
  });
  document.getElementById("btn-queue-hdds").addEventListener("click", () => {
    enqueuePaths(state.drives.filter((d) => d.media_type !== "SSD").map((d) => d.path));
  });
  document.getElementById("btn-queue-all-drives").addEventListener("click", () => {
    enqueuePaths(state.drives.map((d) => d.path));
  });
  document.getElementById("btn-queue-data-drives").addEventListener("click", () => {
    enqueuePaths(state.drives.filter((d) => d.letter.toUpperCase() !== "C:").map((d) => d.path));
  });
  document.getElementById("btn-queue-clear").addEventListener("click", async () => {
    const res = await api("/api/queue/clear", { method: "POST" });
    renderQueue(res.queue);
  });
  document.getElementById("btn-queue-start").addEventListener("click", async () => {
    try {
      const res = await api("/api/queue/start", {
        method: "POST",
        body: JSON.stringify({
          cross_drive: document.getElementById("scan-cross").checked,
          probe_media: document.getElementById("scan-probe").checked,
          shutdown_after: document.getElementById("scan-shutdown-after").checked,
          parallel_physical_disks: document.getElementById("scan-parallel-disks").checked,
        }),
      });
      if (res.queue) renderQueue(res.queue);
      if (res.queued && !res.started) {
        showToast("Scan queue armed — will start after current job.");
      }
      pollJobStatus();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.getElementById("scan-multithread-hash").addEventListener("change", async (e) => {
    document.getElementById("set-multithread-hash").checked = e.target.checked;
    await api("/api/settings", { method: "POST", body: JSON.stringify({ multithread_hashing: e.target.checked }) });
    showToast(e.target.checked ? "Turbo Multi-Thread Hashing enabled." : "Single-thread hashing enabled.");
  });
  document.getElementById("scan-parallel-disks").addEventListener("change", async (e) => {
    document.getElementById("set-parallel-disks").checked = e.target.checked;
    await api("/api/settings", { method: "POST", body: JSON.stringify({ parallel_physical_disks: e.target.checked }) });
    showToast(e.target.checked ? "Parallel Physical HDD scanning enabled." : "Sequential queue mode enabled.");
  });
  document.getElementById("scan-shutdown-after").addEventListener("change", async (e) => {
    await api("/api/jobs/shutdown-after", {
      method: "POST",
      body: JSON.stringify({ enabled: e.target.checked }),
    });
  });
  document.getElementById("btn-abort-shutdown").addEventListener("click", async () => {
    const res = await api("/api/power/abort-shutdown", { method: "POST" });
    showToast(res.message || "Shutdown aborted.");
    loadQueue();
    pollJobStatus();
  });

  document.getElementById("btn-cancel-job").addEventListener("click", () => api("/api/jobs/cancel", { method: "POST" }));
  document.getElementById("btn-vid-cancel").addEventListener("click", () => api("/api/jobs/cancel", { method: "POST" }));
  document.getElementById("btn-img-cancel").addEventListener("click", () => api("/api/jobs/cancel", { method: "POST" }));
  document.getElementById("dupes-cross").addEventListener("change", () => { state.dupesOffset = 0; loadDuplicates(); });
  document.getElementById("dupes-hide-sys").addEventListener("change", async (e) => {
    document.getElementById("set-hide-sys-libs").checked = e.target.checked;
    await api("/api/settings", { method: "POST", body: JSON.stringify({ hide_system_libraries: e.target.checked }) });
    state.dupesOffset = 0;
    loadDuplicates();
  });
  document.getElementById("trash-min-score").addEventListener("change", () => { state.trashOffset = 0; loadTrash(); });

  document.getElementById("btn-dupes-select-rec").addEventListener("click", () => {
    document.querySelectorAll(".dupe-cb").forEach((c) => {
      if (!c.disabled) c.checked = c.dataset.recommended === "1";
    });
    updatePageCounts();
  });
  document.getElementById("btn-dupes-deselect").addEventListener("click", () => {
    document.querySelectorAll(".dupe-cb").forEach((c) => { c.checked = false; });
    updatePageCounts();
  });
  document.getElementById("btn-similar-select-old").addEventListener("click", () => {
    document.querySelectorAll(".sim-cb").forEach((c) => {
      if (!c.disabled) c.checked = c.dataset.old === "1";
    });
    updatePageCounts();
  });
  document.getElementById("btn-similar-deselect").addEventListener("click", () => {
    document.querySelectorAll(".sim-cb").forEach((c) => { c.checked = false; });
    updatePageCounts();
  });
  document.getElementById("btn-trash-select-all").addEventListener("click", () => {
    document.querySelectorAll(".trash-cb").forEach((c) => { if (!c.disabled) c.checked = true; });
    updatePageCounts();
  });
  document.getElementById("btn-trash-deselect").addEventListener("click", () => {
    document.querySelectorAll(".trash-cb").forEach((c) => { c.checked = false; });
    updatePageCounts();
  });
  document.getElementById("btn-videos-select-all").addEventListener("click", () => {
    document.querySelectorAll(".vid-cb").forEach((c) => { if (!c.disabled) c.checked = true; });
  });
  document.getElementById("btn-images-select-all").addEventListener("click", () => {
    document.querySelectorAll(".img-cb").forEach((c) => { if (!c.disabled) c.checked = true; });
  });

  document.getElementById("btn-dupes-clean").addEventListener("click", () => runCleanup(".dupe-cb", "quarantine"));
  document.getElementById("btn-dupes-hardlink").addEventListener("click", () => runCleanup(".dupe-cb", "hardlink"));
  document.getElementById("btn-similar-clean").addEventListener("click", () => runCleanup(".sim-cb", "quarantine"));
  document.getElementById("btn-trash-clean").addEventListener("click", () => runCleanup(".trash-cb", "quarantine"));

  async function submitVideoEncode(skipConfirm) {
    try {
      const checkedCbs = Array.from(document.querySelectorAll(".vid-cb")).filter((c) => c.checked);
      const ids = checkedCbs.map((c) => Number(c.value));
      if (!ids.length) return showToast("Select at least one video.");
      const encoder = document.getElementById("vid-encoder").value;
      const profile = document.getElementById("vid-profile").value;
      const container = document.getElementById("vid-container").value;
      const hasActiveQueue = (state.videoQueueItems || []).some((i) => i.status === "pending" || i.status === "running");
      if (!skipConfirm && !state.jobRunning && !hasActiveQueue) {
        const ok = await confirmModal(
          "Start 1-by-1 Video Encoding?",
          `Encode ${ids.length} video(s) using ${encoder} (${profile}, .${container})? Each file is verified before swapping.`,
          "Start Encoding"
        );
        if (!ok) return;
      }
      const res = await api("/api/videos/encode", {
        method: "POST",
        body: JSON.stringify({ file_ids: ids, encoder, profile, container }),
      });
      checkedCbs.forEach((c) => { c.checked = false; });
      if (res.queue) renderMediaQueue(res.queue, VIDEO_QUEUE_OPTS);
      if (res.added_count === 0) {
        showToast("Selected video(s) are already in the encode queue.");
      } else if (res.started) {
        const vidBox = document.getElementById("vid-progress-box");
        vidBox.hidden = false;
        document.getElementById("vid-prog-title").textContent = `Starting video encoding (${res.added_count} queued)…`;
        document.getElementById("vid-prog-pct").textContent = "0%";
        document.getElementById("vid-prog-fill").style.width = "0%";
        document.getElementById("vid-prog-msg").textContent = `Initializing FFmpeg (${encoder}, ${profile}, .${container})…`;
        showToast(`Started encoding ${res.added_count} video(s) (${encoder} · ${profile} · .${container}).`);
      } else {
        const afterNote = state.jobRunning && state.activeJobType !== "encode_videos"
          ? " — starts after current job"
          : "";
        showToast(`Queued ${res.added_count} video(s) (${encoder} · ${profile} · .${container})${afterNote}.`);
      }
      await pollJobStatus();
    } catch (err) {
      showToast(`Video encode error: ${err.message}`);
    }
  }

  document.getElementById("btn-videos-encode").addEventListener("click", () => submitVideoEncode(false));
  document.getElementById("btn-videos-queue").addEventListener("click", () => submitVideoEncode(true));
  document.getElementById("btn-vid-queue-clear").addEventListener("click", async () => {
    const res = await api(VIDEO_QUEUE_OPTS.clearUrl, { method: "POST" });
    renderMediaQueue(res.queue, VIDEO_QUEUE_OPTS);
  });

  async function submitImageCompress(skipConfirm) {
    try {
      const checkedCbs = Array.from(document.querySelectorAll(".img-cb")).filter((c) => c.checked);
      const ids = checkedCbs.map((c) => Number(c.value));
      if (!ids.length) return showToast("Select at least one image.");
      const format = document.getElementById("img-format").value;
      const profile = document.getElementById("img-profile").value;
      const hasActiveQueue = (state.imageQueueItems || []).some((i) => i.status === "pending" || i.status === "running");
      if (!skipConfirm && !state.jobRunning && !hasActiveQueue) {
        const ok = await confirmModal(
          "Start 1-by-1 Image Compression?",
          `Compress ${ids.length} image(s) to ${format.toUpperCase()} (${profile})? EXIF, timestamps, and SSIM quality are verified before swapping.`,
          "Start Compressing"
        );
        if (!ok) return;
      }
      const res = await api("/api/images/compress", {
        method: "POST",
        body: JSON.stringify({ file_ids: ids, format, profile }),
      });
      checkedCbs.forEach((c) => { c.checked = false; });
      if (res.queue) renderMediaQueue(res.queue, IMAGE_QUEUE_OPTS);
      if (res.added_count === 0) {
        showToast("Selected image(s) are already in the compress queue.");
      } else if (res.started) {
        const imgBox = document.getElementById("img-progress-box");
        imgBox.hidden = false;
        document.getElementById("img-prog-title").textContent = `Starting image compression (${res.added_count} queued)…`;
        document.getElementById("img-prog-pct").textContent = "0%";
        document.getElementById("img-prog-fill").style.width = "0%";
        document.getElementById("img-prog-msg").textContent = `Preparing encoder (${format.toUpperCase()}, ${profile})…`;
        showToast(`Started compressing ${res.added_count} image(s) (${format.toUpperCase()} · ${profile}).`);
      } else {
        const afterNote = state.jobRunning && state.activeJobType !== "compress_images"
          ? " — starts after current job"
          : "";
        showToast(`Queued ${res.added_count} image(s) (${format.toUpperCase()} · ${profile})${afterNote}.`);
      }
      await pollJobStatus();
    } catch (err) {
      showToast(`Image compress error: ${err.message}`);
    }
  }

  document.getElementById("btn-images-compress").addEventListener("click", () => submitImageCompress(false));
  document.getElementById("btn-images-queue").addEventListener("click", () => submitImageCompress(true));
  document.getElementById("btn-img-queue-clear").addEventListener("click", async () => {
    const res = await api(IMAGE_QUEUE_OPTS.clearUrl, { method: "POST" });
    renderMediaQueue(res.queue, IMAGE_QUEUE_OPTS);
  });

  document.getElementById("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const lines = (v) => v.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        safety_mode: document.getElementById("set-safety-mode").value,
        quarantine_buffer_gb: Number(document.getElementById("set-buffer-gb").value || 5),
        staging_dir: document.getElementById("set-staging-dir").value.trim(),
        protected_paths: lines(document.getElementById("set-protected").value),
        priority_keep_paths: lines(document.getElementById("set-priority").value),
        whitelisted_paths: lines(document.getElementById("set-whitelisted-paths").value),
        hide_system_libraries: document.getElementById("set-hide-sys-libs").checked,
        min_duplicate_bytes: Number(document.getElementById("set-min-dup-bytes").value || 1024),
        multithread_hashing: document.getElementById("set-multithread-hash").checked,
        hash_threads: Number(document.getElementById("set-hash-threads").value || 4),
        parallel_physical_disks: document.getElementById("set-parallel-disks").checked,
        debug_logs: document.getElementById("set-debug-logs").checked,
      }),
    });
    document.getElementById("scan-multithread-hash").checked = document.getElementById("set-multithread-hash").checked;
    document.getElementById("scan-parallel-disks").checked = document.getElementById("set-parallel-disks").checked;
    document.getElementById("dupes-hide-sys").checked = document.getElementById("set-hide-sys-libs").checked;
    showToast("Settings saved.");
  });

  document.getElementById("btn-diag-refresh").addEventListener("click", loadDiagnostics);

  let histTimer = null;
  document.getElementById("history-search").addEventListener("input", () => {
    clearTimeout(histTimer);
    histTimer = setTimeout(() => { state.historyOffset = 0; loadHistory(); }, 250);
  });
  document.getElementById("history-action-filter").addEventListener("change", () => { state.historyOffset = 0; loadHistory(); });
  document.getElementById("history-status-filter").addEventListener("change", () => { state.historyOffset = 0; loadHistory(); });
  document.getElementById("btn-history-select-restorable").addEventListener("click", () => {
    document.querySelectorAll(".hist-cb").forEach((c) => { if (!c.disabled) c.checked = true; });
    updatePageCounts();
  });
  document.getElementById("btn-history-deselect").addEventListener("click", () => {
    document.querySelectorAll(".hist-cb").forEach((c) => { c.checked = false; });
    updatePageCounts();
  });
  document.getElementById("btn-history-restore-selected").addEventListener("click", () => {
    const ids = Array.from(document.querySelectorAll(".hist-cb")).filter((c) => c.checked).map((c) => Number(c.value));
    restoreHistoryIds(ids);
  });
  document.getElementById("btn-history-export").addEventListener("click", () => {
    const params = new URLSearchParams({ format: "csv" });
    if (state.volumeId) params.set("volume_id", state.volumeId);
    const actionType = document.getElementById("history-action-filter").value;
    const statusFilter = document.getElementById("history-status-filter").value;
    const search = document.getElementById("history-search").value.trim();
    if (actionType) params.set("action_type", actionType);
    if (statusFilter) params.set("status", statusFilter);
    if (search) params.set("q", search);
    window.location.href = `/api/history/export?${params}`;
  });
  document.getElementById("btn-clear-whitelist").addEventListener("click", async () => {
    const ok = await confirmModal("Clear All Whitelists?", "Remove all whitelisted duplicate blocks, version families, and ignored folders?", "Clear Whitelists");
    if (!ok) return;
    await api("/api/whitelist/remove", { method: "POST", body: JSON.stringify({ clear_all: true }) });
    showToast("Whitelists cleared.");
    loadQuarantineAndSettings();
  });
  document.getElementById("btn-flush-quarantine").addEventListener("click", async () => {
    const ok = await confirmModal("Empty All Quarantine?", "Permanently delete all files currently in quarantine across online drives?", "Empty Quarantine");
    if (!ok) return;
    const res = await api("/api/quarantine/flush", { method: "POST" });
    showToast(`Flushed quarantine, freed ${fmtBytes(res.freed_bytes)}.`);
    loadQuarantineAndSettings();
    loadOverview();
  });
}

(async function init() {
  wireEvents();
  await Promise.all([loadDrives(), loadQueue(), loadVideoQueue(), loadImageQueue(), loadOverview(), loadQuarantineAndSettings()]);
  pollJobStatus();
})();
