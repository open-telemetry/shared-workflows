(() => {
  const statusLine = document.getElementById("status-line");
  const tbody = document.getElementById("repo-table-body");
  const updatedAtEl = document.getElementById("updated-at");

  const filterSearch = document.getElementById("filter-search");
  const filterStatus = document.getElementById("filter-status");
  const filterLevel = document.getElementById("filter-level");
  const filterInfo = document.getElementById("filter-info");

  let dataset = null;

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function statusBadge(repo) {
    if (repo.dashboard_status === "passing") {
      return '<span class="badge passing">&#10003; Passing</span>';
    }
    if (repo.dashboard_status === "failing") {
      const days = repo.consecutive_failing_days || 1;
      return `<span class="badge failing">! Drift (${days}d)</span>`;
    }
    return '<span class="badge undeclared">&#10007; Undeclared</span>';
  }

  function mainReviewsBadge(info) {
    const count = info.main_branch_required_approving_review_count;
    const tier = info.main_branch_required_reviews_status;
    if (typeof count !== "number") {
      return '<span class="badge neutral">-</span>';
    }
    if (tier === "green") {
      return `<span class="badge passing">${escapeHtml(count)}</span>`;
    }
    if (tier === "yellow") {
      return `<span class="badge failing">${escapeHtml(count)}</span>`;
    }
    return `<span class="badge undeclared">${escapeHtml(count)}</span>`;
  }

  function boolBadge(flag, trueLabel = "Yes", falseLabel = "No") {
    return flag
      ? `<span class="badge passing">${escapeHtml(trueLabel)}</span>`
      : `<span class="badge neutral">${escapeHtml(falseLabel)}</span>`;
  }

  function renderCheckDetails(repo) {
    const items = (repo.checks || [])
      .map((check) => {
        const cls =
          check.status === "pass"
            ? "check-pass"
            : check.status === "fail"
              ? "check-fail"
              : "check-muted";
        const tag = check.status.toUpperCase();
        return `<li><strong class="${cls}">[${escapeHtml(tag)}]</strong> <code>${escapeHtml(check.level)}</code> ${escapeHtml(check.title)} — ${escapeHtml(check.detail)}</li>`;
      })
      .join("");
    return `<details><summary>Checks (${(repo.checks || []).length})</summary><ul class="check-list">${items}</ul></details>`;
  }

  function matchesFilters(repo) {
    const query = filterSearch.value.trim().toLowerCase();
    if (query && !repo.repository.toLowerCase().includes(query)) {
      return false;
    }
    if (filterStatus.value !== "all" && repo.dashboard_status !== filterStatus.value) {
      return false;
    }
    if (filterLevel.value !== "all" && repo.declared_level !== filterLevel.value) {
      return false;
    }
    const info = repo.informational || {};
    if (filterInfo.value === "has-threat-model" && !info.has_threat_model) {
      return false;
    }
    if (filterInfo.value === "missing-threat-model" && info.has_threat_model) {
      return false;
    }
    if (filterInfo.value === "has-insights" && !info.has_security_insights) {
      return false;
    }
    if (filterInfo.value === "has-zizmor" && !info.has_zizmor) {
      return false;
    }
    if (filterInfo.value === "reviews-red" && info.main_branch_required_reviews_status !== "red") {
      return false;
    }
    if (filterInfo.value === "reviews-yellow" && info.main_branch_required_reviews_status !== "yellow") {
      return false;
    }
    if (filterInfo.value === "reviews-green" && info.main_branch_required_reviews_status !== "green") {
      return false;
    }
    return true;
  }

  function render() {
    if (!dataset) {
      return;
    }
    const repos = (dataset.repositories || []).filter(matchesFilters);
    statusLine.textContent = `Showing ${repos.length} of ${(dataset.repositories || []).length} repositories`;

    if (repos.length === 0) {
      tbody.innerHTML =
        '<tr><td colspan="10">No repositories match the current filters.</td></tr>';
      return;
    }

    tbody.innerHTML = repos
      .map((repo) => {
        const info = repo.informational || {};
        const score =
          typeof info.scorecard_rolling_median === "number"
            ? info.scorecard_rolling_median.toFixed(1)
            : "-";
        const insightsLabel = info.has_security_insights
          ? info.security_insights_version
            ? `v${info.security_insights_version}`
            : "Yes"
          : "No";

        return `<tr>
          <td><a href="${escapeHtml(repo.html_url)}">${escapeHtml(repo.repository)}</a></td>
          <td>${statusBadge(repo)}</td>
          <td><code>${escapeHtml(repo.declared_level)}</code></td>
          <td><code>${escapeHtml(repo.observed_level)}</code></td>
          <td>${escapeHtml(score)}</td>
          <td>${mainReviewsBadge(info)}</td>
          <td>${boolBadge(info.has_threat_model)}</td>
          <td>${boolBadge(info.has_security_insights, insightsLabel, "No")}</td>
          <td>${boolBadge(info.has_zizmor)}</td>
          <td>${renderCheckDetails(repo)}</td>
        </tr>`;
      })
      .join("");
  }

  function renderSummary(summary) {
    document.getElementById("stat-total").textContent = String(summary.repository_count ?? 0);
    document.getElementById("stat-passing").textContent = String(summary.by_status?.passing ?? 0);
    document.getElementById("stat-failing").textContent = String(summary.by_status?.failing ?? 0);
    document.getElementById("stat-undeclared").textContent = String(summary.by_status?.undeclared ?? 0);
    document.getElementById("stat-threat-models").textContent = String(summary.informational?.has_threat_model ?? 0);
    document.getElementById("stat-insights").textContent = String(summary.informational?.has_security_insights ?? 0);
    updatedAtEl.textContent = summary.collected_at
      ? `Updated ${summary.collected_at}`
      : "";
  }

  async function init() {
    try {
      const response = await fetch("data/latest.json", { cache: "no-cache" });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      dataset = await response.json();
      renderSummary(dataset.summary || {});
      render();
    } catch (error) {
      statusLine.textContent = `Could not load report data (${error.message}).`;
    }
  }

  [filterSearch, filterStatus, filterLevel, filterInfo].forEach((el) => {
    el.addEventListener("input", render);
    el.addEventListener("change", render);
  });

  init();
})();
