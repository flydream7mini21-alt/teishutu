    const historyPageSize = 10;
    let historyOffset = 0;
    let historyRequestId = 0;
    let historyLoaded = false;
    let experiments = [];
    let experimentsLoaded = false;
    let experimentRunPendingRefresh = false;
    let historyHasPrevious = false;
    let historyHasNext = false;
    let appRunning = false;
    let wasRunning = false;
    let activeExperimentId = null;
    let experimentsLoading = false;
    let selectedReservationTime = null;
    let lastReservationRefresh = 0;
    const experimentNavigation = window.experimentNavigation;
    const experimentCreateContext = experimentNavigation
      ? experimentNavigation.readCreateContext(window.location.search)
      : null;
    const experimentReturnContext = experimentNavigation &&
      ["migration", "reservations"].includes(document.body.dataset.page)
      ? experimentNavigation.readReturnContext(window.location.search, document.body.dataset.page)
      : null;
    let experimentReturnHandled = false;
    const labels = { pending: "未実行", active: "実行中…", complete: "完了", failed: "失敗" };
    const activityLabels = {
      "load-test": "商品登録APIの負荷テスト",
      migration: "顧客データ移行",
      reservation: "予約・Go予約競合・予約台帳移行"
    };
    const actionLabels = {
      "load-test": "負荷テスト",
      "dry-run": "お試し確認",
      migrate: "顧客データの本移行",
      "reservation-race": "Go予約競合テスト",
      "reservation-seed": "予約サンプル準備",
      "reservation-dry-run": "予約台帳のお試し確認",
      "reservation-migrate": "予約台帳の本移行"
    };
    const escapeHTML = value => String(value).replace(/[&<>"']/g, char => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[char]));
    function updateExperimentSelectors() {
      for (const [selectorId, activity, emptyId] of [
        ["load-experiment", "load-test", "load-experiment-empty"],
        ["migration-experiment", "migration", "migration-experiment-empty"],
        ["reservation-booking-experiment", "reservation", "reservation-booking-experiment-empty"],
        ["reservation-experiment", "reservation", "reservation-experiment-empty"],
        ["reservation-migration-experiment", "reservation", "reservation-migration-experiment-empty"]
      ]) {
        const select = document.getElementById(selectorId);
        if (!select) continue;
        const selected = select.value;
        const available = experiments.filter(
          experiment => experiment.activity === activity && experiment.status === "planned"
        );
        select.innerHTML =
          '<option value="">この実行をノートに関連付けない</option>' +
          available.map(experiment =>
            `<option value="${escapeHTML(experiment.id)}">${escapeHTML(experiment.title)}</option>`
          ).join("");
        if (available.some(experiment => experiment.id === selected)) {
          select.value = selected;
        }
        const emptyMessage = document.getElementById(emptyId);
        if (emptyMessage) emptyMessage.hidden = available.length > 0;
      }
    }
    function applyReturnedExperimentSelection() {
      if (!experimentReturnContext || experimentReturnHandled) return false;
      const select = document.getElementById(experimentReturnContext.selector);
      const selected = experimentNavigation.selectReturnedExperiment(
        experimentReturnContext,
        experiments,
        select
      );
      experimentReturnHandled = true;
      const url = new URL(window.location.href);
      url.searchParams.delete("experimentId");
      url.searchParams.delete("selector");
      window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
      return selected;
    }
    function renderExperimentRun(run) {
      const timestamp = new Date(run.recorded_at).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" });
      if (run.status === "conflict") {
        return `<div class="experiment-run"><strong>予約の競合を拒否</strong><p>${escapeHTML(timestamp)} / ${escapeHTML(run.error || "別の予約が先に登録されました。")}</p></div>`;
      }
      if (run.status === "failed") {
        return `<div class="experiment-run"><strong>${escapeHTML(actionLabels[run.action] || run.action)}・失敗</strong><p>${escapeHTML(timestamp)}</p><p class="error">${escapeHTML(run.error || "エラーの詳細は実行ログを確認してください。")}</p></div>`;
      }
      if (run.action === "reservation-race") {
        const detailRows = (run.details || []).map(result =>
          `<tr><td>${Number(result.number)}</td><td>${result.won ? "予約成功" : result.conflict ? "競合拒否" : "エラー"}</td><td>${Number(result.status_code) || "—"}</td><td>${Number(result.latency_ms).toFixed(2)} ms</td><td>${escapeHTML(result.error || "—")}</td></tr>`
        ).join("");
        return `<div class="experiment-run"><strong>Go予約競合テスト・${run.duplicate_prevented ? "二重予約なし" : "確認が必要"}</strong><p>${escapeHTML(timestamp)} / 試行 ${Number(run.attempts).toLocaleString("ja-JP")}回・Go同時実行 ${Number(run.concurrency).toLocaleString("ja-JP")}・予約成功 ${Number(run.winners).toLocaleString("ja-JP")}件・競合拒否 ${Number(run.conflicts).toLocaleString("ja-JP")}件・その他の失敗 ${Number(run.failed).toLocaleString("ja-JP")}件</p><details><summary>全アクセスの詳細 (${(run.details || []).length}件)</summary><div class="table-wrap"><table><thead><tr><th>試行</th><th>結果</th><th>HTTP</th><th>応答時間</th><th>エラー</th></tr></thead><tbody>${detailRows}</tbody></table></div></details></div>`;
      }
      if (run.action === "reservation-booking") {
        return `<div class="experiment-run"><strong>予約・成功</strong><p>${escapeHTML(timestamp)} / 設備 ${escapeHTML(run.resource_id)}・${escapeHTML(run.date)} ${escapeHTML(run.start_time)}〜${escapeHTML(run.end_time)}</p></div>`;
      }
      if (run.action === "load-test") {
        return `<div class="experiment-run"><strong>負荷テスト・成功</strong><p>${escapeHTML(timestamp)} / 目標 ${Number(run.target_rps).toLocaleString("ja-JP")} RPS・同時実行 ${Number(run.concurrency).toLocaleString("ja-JP")}・成功 ${Number(run.succeeded).toLocaleString("ja-JP")} / 失敗 ${Number(run.failed).toLocaleString("ja-JP")}</p><p>実測 ${Number(run.successful_requests_per_second).toFixed(1)} RPS・平均 ${Number(run.average_latency_ms).toFixed(1)} ms・P95 ${Number(run.p95_latency_ms).toFixed(1)} ms</p><a href="/api/load-tests/${encodeURIComponent(run.history_id)}/report" target="_blank" rel="noopener">負荷テスト詳細レポートを開く</a></div>`;
      }
      if (run.action.startsWith("reservation-")) {
        const summary = run.action === "reservation-seed"
          ? `予約台帳 ${Number(run.source_rows || 0).toLocaleString("ja-JP")}件を準備しました。`
          : `読み込み ${Number(run.source_rows || 0).toLocaleString("ja-JP")}件・移行可能 ${Number(run.valid_rows || 0).toLocaleString("ja-JP")}件・除外 ${Number(run.rejected_rows || 0).toLocaleString("ja-JP")}件・移行先 ${run.destination_rows === null ? "—" : Number(run.destination_rows || 0).toLocaleString("ja-JP")}件`;
        const report = run.report_path || "data\\reservation-migration-report.json";
        return `<div class="experiment-run"><strong>${escapeHTML(actionLabels[run.action] || run.action)}・${escapeHTML(run.report_status || "完了")}</strong><p>${escapeHTML(timestamp)} / ${escapeHTML(summary)}</p><p>件数一致 ${run.row_count_matches === null || run.row_count_matches === undefined ? "未確認" : run.row_count_matches ? "はい" : "いいえ"}・内容一致 ${run.content_matches === null || run.content_matches === undefined ? "未確認" : run.content_matches ? "はい" : "いいえ"}・レポート: <code>${escapeHTML(report)}</code></p></div>`;
      }
      const checks = run.row_count_matches === null
        ? "照合なし（お試し確認）"
        : `件数一致 ${run.row_count_matches ? "はい" : "いいえ"}・内容一致 ${run.content_matches ? "はい" : "いいえ"}`;
      return `<div class="experiment-run"><strong>${escapeHTML(actionLabels[run.action] || run.action)}・${escapeHTML(run.report_status || "完了")}</strong><p>${escapeHTML(timestamp)} / 読み込み ${Number(run.source_rows || 0).toLocaleString("ja-JP")}・移行可能 ${Number(run.valid_rows || 0).toLocaleString("ja-JP")}・除外 ${Number(run.rejected_rows || 0).toLocaleString("ja-JP")}・移行先 ${run.destination_rows === null ? "—" : Number(run.destination_rows || 0).toLocaleString("ja-JP")}</p><p>${escapeHTML(checks)}・レポート: <code>data\\migration-report.json</code></p></div>`;
    }
    function renderExperiments() {
      const list = document.getElementById("experiment-list");
      if (!list) return;
      if (!experiments.length) {
        list.innerHTML = '<p class="hint">検証ノートはまだありません。課題・仮説・条件を記録してから検証を始めましょう。</p>';
        return;
      }
      list.innerHTML = experiments.map(experiment => {
        const status = experiment.status === "reviewed" ? "振り返り済み" : "計画中";
        const runs = experiment.runs.length
          ? experiment.runs.map(renderExperimentRun).join("")
          : '<p class="hint">実行結果はまだありません。対応する機能の画面でこのノートを選んで実行してください。</p>';
        const timeline = experiment.events.length
          ? `<h4>実行中のリアルタイム記録 (${experiment.events.length}件)</h4><ol class="experiment-timeline">${experiment.events.map(event => {
            const timestamp = new Date(event.recorded_at).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" });
            const countText = event.counts
              ? ` / ${Object.entries(event.counts).map(([key, value]) => `${key}: ${Number(value).toLocaleString("ja-JP")}`).join("・")}`
              : "";
            return `<li><time>${escapeHTML(timestamp)}</time><br><strong>${escapeHTML(event.title)}</strong><br>${escapeHTML(event.detail)}${escapeHTML(countText)}</li>`;
          }).join("")}</ol>`
          : '<p class="hint">実行タイムラインはまだありません。処理を開始すると進捗がここに追加されます。</p>';
        return `<article class="experiment-entry" data-experiment-id="${escapeHTML(experiment.id)}"><div class="experiment-heading"><h3>${escapeHTML(experiment.title)}</h3><span class="badge">${status}・${escapeHTML(activityLabels[experiment.activity] || experiment.activity)}</span></div><p><strong>課題:</strong> ${escapeHTML(experiment.problem)}</p><p><strong>仮説:</strong> ${escapeHTML(experiment.hypothesis)}</p><p><strong>検証条件:</strong> ${escapeHTML(experiment.conditions)}</p><p><strong>期待する結果:</strong> ${escapeHTML(experiment.expected_result)}</p>${timeline}<h4>実行履歴 (${experiment.runs.length}回)</h4>${runs}<div class="form-grid"><label>振り返り<textarea class="experiment-observation" maxlength="2000" required>${escapeHTML(experiment.observation)}</textarea></label><label>次の一手<textarea class="experiment-next-action" maxlength="1000" required>${escapeHTML(experiment.next_action)}</textarea></label></div><div class="actions"><button type="button" class="secondary save-experiment-reflection">振り返りを保存</button><a href="/api/experiments/${encodeURIComponent(experiment.id)}/report" download>検証ノートをMarkdownでダウンロード（.md）</a></div></article>`;
      }).join("");
    }
    async function loadExperiments() {
      if (experimentsLoading) return;
      const message = document.getElementById("experiment-list-message");
      experimentsLoading = true;
      try {
        const response = await fetch("/api/experiments", { cache: "no-store" });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "検証ノートを読み込めませんでした。");
        const drafts = new Map(
          [...document.querySelectorAll(".experiment-entry")].map(card => [
            card.dataset.experimentId,
            {
              observation: card.querySelector(".experiment-observation").value,
              nextAction: card.querySelector(".experiment-next-action").value
            }
          ])
        );
        experiments = result.experiments;
        renderExperiments();
        document.querySelectorAll(".experiment-entry").forEach(card => {
          const draft = drafts.get(card.dataset.experimentId);
          if (draft) {
            card.querySelector(".experiment-observation").value = draft.observation;
            card.querySelector(".experiment-next-action").value = draft.nextAction;
          }
        });
        updateExperimentSelectors();
        const returnedSelectionApplied = applyReturnedExperimentSelection();
        if (message) {
          message.textContent = `${experiments.length.toLocaleString("ja-JP")}件の検証ノート`;
          if (returnedSelectionApplied) message.textContent += "。作成したノートを選択しました。";
        }
        experimentsLoaded = true;
      } catch (error) {
        if (message) message.textContent = error.message;
      } finally {
        experimentsLoading = false;
      }
    }
    async function createExperiment(event) {
      event.preventDefault();
      const message = document.getElementById("experiment-form-message");
      message.textContent = "";
      const payload = {
        title: document.getElementById("experiment-title").value,
        activity: document.getElementById("experiment-activity").value,
        problem: document.getElementById("experiment-problem").value,
        hypothesis: document.getElementById("experiment-hypothesis").value,
        conditions: document.getElementById("experiment-conditions").value,
        expected_result: document.getElementById("experiment-expected").value
      };
      try {
        const response = await fetch("/api/experiments", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "検証ノートを保存できませんでした。");
        if (experimentCreateContext) {
          const returnUrl = experimentNavigation.buildReturnUrl(
            experimentCreateContext,
            result.experiment && result.experiment.id
          );
          if (returnUrl) {
            window.location.assign(returnUrl);
            return;
          }
          message.textContent = "保存しましたが、元の画面へ戻れませんでした。予約・移行画面から開き直してください。";
          await loadExperiments();
          return;
        }
        document.getElementById("experiment-form").reset();
        message.textContent = "保存しました。実行画面でこのノートを選択できます。";
        await loadExperiments();
      } catch (error) {
        message.textContent = error.message;
      }
    }
    async function saveExperimentReflection(button) {
      const card = button.closest(".experiment-entry");
      const message = document.getElementById("experiment-list-message");
      button.disabled = true;
      try {
        const response = await fetch(`/api/experiments/${encodeURIComponent(card.dataset.experimentId)}/reflection`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            observation: card.querySelector(".experiment-observation").value,
            next_action: card.querySelector(".experiment-next-action").value
          })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "振り返りを保存できませんでした。");
        await loadExperiments();
        message.textContent = result.experiment.status === "reviewed"
          ? "振り返りを保存しました。このノートは完了扱いになりました。"
          : "振り返りを保存しました。実行後に記録するとノートを完了できます。";
      } catch (error) {
        message.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    }
    async function startAction(action, payload = null) {
      try {
        const options = { method: "POST" };
        if (payload) {
          options.headers = { "Content-Type": "application/json" };
          options.body = JSON.stringify(payload);
        }
        const response = await fetch(`/api/actions/${action}`, options);
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "開始できませんでした");
        activeExperimentId = payload?.experiment_id || null;
        if (activeExperimentId) experimentRunPendingRefresh = true;
        await refresh();
      } catch (error) {
        document.getElementById("error").textContent = error.message;
        document.getElementById("error").hidden = false;
      }
    }
    function renderSummary(summary) {
      if (!summary) return "処理を実行すると件数と照合結果がここに表示されます。";
      const metric = (label, value) => `<div class="metric">${label}<strong>${escapeHTML(value ?? "—")}</strong></div>`;
      let html = `<div class="metrics">${metric("読み込み件数", summary.source_rows)}${metric("移行できる件数", summary.valid_rows)}${metric("除外件数", summary.rejected_rows)}`;
      if (summary.destination_rows !== null && summary.destination_rows !== undefined) html += metric("移行先件数", summary.destination_rows);
      html += "</div>";
      if (summary.status) html += `<p><strong>結果: ${escapeHTML(summary.status)}</strong>（件数一致: ${summary.row_count_matches === null ? "未確認" : summary.row_count_matches ? "はい" : "いいえ"} / 内容一致: ${summary.content_matches === null ? "未確認" : summary.content_matches ? "はい" : "いいえ"}）</p>`;
      if (summary.rejected_records?.length) html += `<details><summary>除外された行と理由 (${summary.rejected_records.length}件)</summary><ul>${summary.rejected_records.map(row => `<li>行 ${escapeHTML(row.source_row)}: ${row.errors.map(escapeHTML).join("、")}</li>`).join("")}</ul></details>`;
      if (summary.conflicts?.length) html += `<details><summary>移行先で競合した予約枠 (${summary.conflicts.length}件)</summary><ul>${summary.conflicts.map(row => `<li>行 ${escapeHTML(row.source_row)}: ${row.errors.map(escapeHTML).join("、")}</li>`).join("")}</ul></details>`;
      if (summary.report_path) html += `<p>詳しい結果: <code>${escapeHTML(summary.report_path)}</code></p>`;
      return html;
    }
    function updateReservationSubmit() {
      const name = document.getElementById("reservation-name");
      const submit = document.getElementById("reservation-submit");
      if (!name || !submit) return;
      const nameReady = name.value.trim().length > 0;
      submit.disabled = appRunning || !selectedReservationTime || !nameReady;
    }
    function reservationTimeToMinutes(value) {
      if (!/^([01]\d|2[0-3]):([0-5]\d)$/.test(String(value))) return null;
      const [hour, minute] = String(value).split(":").map(Number);
      return hour * 60 + minute;
    }
    function findOverlappingReservationIndexes(reservations) {
      const overlapping = new Set();
      reservations.forEach((left, leftIndex) => {
        const leftStart = reservationTimeToMinutes(left.start_time);
        const leftEnd = reservationTimeToMinutes(left.end_time);
        if (leftStart === null || leftEnd === null || leftEnd <= leftStart) return;
        reservations.forEach((right, rightIndex) => {
          if (leftIndex === rightIndex) return;
          if (left.resource_id !== right.resource_id || left.date !== right.date) return;
          const rightStart = reservationTimeToMinutes(right.start_time);
          const rightEnd = reservationTimeToMinutes(right.end_time);
          if (rightStart === null || rightEnd === null || rightEnd <= rightStart) return;
          if (leftStart < rightEnd && rightStart < leftEnd) {
            overlapping.add(leftIndex);
            overlapping.add(rightIndex);
          }
        });
      });
      return overlapping;
    }
    function reservationsOverlapSlot(reservations, start, end) {
      const slotStart = reservationTimeToMinutes(start);
      const slotEnd = reservationTimeToMinutes(end);
      if (slotStart === null || slotEnd === null) return false;
      return reservations.some(reservation => {
        const reservationStart = reservationTimeToMinutes(reservation.start_time);
        const reservationEnd = reservationTimeToMinutes(reservation.end_time);
        return reservationStart !== null && reservationEnd !== null &&
          reservationEnd > reservationStart &&
          slotStart < reservationEnd && reservationStart < slotEnd;
      });
    }
    function renderReservationSlots(schedule) {
      const booked = new Map();
      schedule.reservations.forEach(reservation => {
        if (!booked.has(reservation.start_time)) booked.set(reservation.start_time, []);
        booked.get(reservation.start_time).push(reservation);
      });
      const available = new Set(schedule.available_start_times);
      const container = document.getElementById("reservation-slots");
      container.innerHTML = schedule.start_times.map((start, index) => {
        const reservationsAtStart = booked.get(start) || [];
        const reservation = reservationsAtStart[0];
        const isPast = !reservation && !available.has(start);
        const end = schedule.end_times[index];
        const isSelected = !reservation && selectedReservationTime === start;
        const overlapping = reservationsOverlapSlot(schedule.reservations, start, end);
        const stateClass = overlapping ? " warning" : reservation || isPast ? " booked" : " available";
        const warningText = overlapping
          ? '<strong>！ 重なりあり：予約時間が重複しています</strong>'
          : "";
        return `<label class="slot-option${stateClass}"${overlapping ? ' role="alert"' : ""}><span><input type="radio" name="reservation-slot" value="${escapeHTML(start)}"${isSelected ? " checked" : ""}${reservation || overlapping || isPast || appRunning ? " disabled" : ""} aria-label="${escapeHTML(start)}〜${escapeHTML(end)}${overlapping ? "、予約時間の重なりあり" : reservation ? "、予約済み" : isPast ? "、受付終了" : "、空き"}"> ${escapeHTML(start)}〜${escapeHTML(end)}</span>${warningText}<strong>${reservation ? `予約済み: ${escapeHTML(reservation.user_name)}` : isPast ? "受付終了" : "空き"}</strong></label>`;
      }).join("");
      container.querySelectorAll('input[name="reservation-slot"]').forEach(input => {
        input.addEventListener("change", () => {
          selectedReservationTime = input.value;
          updateReservationSubmit();
        });
      });
      if (selectedReservationTime && (booked.has(selectedReservationTime) ||
          !schedule.available_start_times.includes(selectedReservationTime))) selectedReservationTime = null;
      updateReservationSubmit();
    }
    async function refreshReservations() {
      const resourceId = document.getElementById("reservation-resource").value;
      const selectedDate = document.getElementById("reservation-date").value;
      if (!resourceId || !selectedDate) return;
      const message = document.getElementById("reservation-message");
      try {
        const query = new URLSearchParams({ resource_id: resourceId, date: selectedDate });
        const response = await fetch(`/api/reservations?${query}`, { cache: "no-store" });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "予約枠を読み込めませんでした。");
        renderReservationSlots(result);
        lastReservationRefresh = Date.now();
        if (!message.textContent.startsWith("予約しました") &&
            !message.textContent.startsWith("直前に別")) {
          const overlapIndexes = findOverlappingReservationIndexes(result.reservations);
          const overlapCount = overlapIndexes.size;
          message.textContent = overlapCount
            ? `重なり警告: ${overlapCount}件の予約に時間の重なりがあります。「！」の枠と予約一覧を確認してください。`
            : `${result.reservations.length}件予約済みです。直前の変更を避けるため、予約前に空き状況を再確認します。`;
        }
      } catch (error) {
        message.textContent = error.message;
      }
    }
    async function submitReservation() {
      const message = document.getElementById("reservation-message");
      if (!selectedReservationTime) {
        message.textContent = "先に空いている時間を選んでください。";
        return;
      }
      const payload = {
        resource_id: document.getElementById("reservation-resource").value,
        date: document.getElementById("reservation-date").value,
        start_time: selectedReservationTime,
        end_time: document.querySelector(`input[name="reservation-slot"][value="${selectedReservationTime}"]`)
          ?.closest("label").querySelector("span").textContent.split("〜")[1],
        user_name: document.getElementById("reservation-name").value.trim()
      };
      const experimentId = document.getElementById("reservation-booking-experiment").value;
      if (experimentId) payload.experiment_id = experimentId;
      try {
        const response = await fetch("/api/reservations", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const result = await response.json();
        if (response.status === 409) {
          selectedReservationTime = null;
          message.textContent = `${result.error || "直前に別の方が予約されました。別の空き時間を選んでください。"}${result.note_warning ? ` ${result.note_warning}` : ""}`;
          await refreshReservations();
          if (experimentId) await loadExperiments();
          return;
        }
        if (!response.ok) throw new Error(result.error || "予約を登録できませんでした。");
        selectedReservationTime = null;
        message.textContent = `予約しました: ${result.reservation.resource_name} ${result.reservation.date} ${result.reservation.start_time}〜${result.reservation.end_time}${result.note_warning ? ` / ${result.note_warning}` : ""}`;
        await refreshReservations();
        await refreshReservationList();
        if (experimentId) await loadExperiments();
      } catch (error) {
        message.textContent = error.message;
      } finally {
        updateReservationSubmit();
      }
    }
    function openReservationEdit(reservation) {
      const dialog = document.getElementById("reservation-edit-dialog");
      if (!dialog) return;
      document.getElementById("reservation-edit-id").value = reservation.reservation_id;
      document.getElementById("reservation-edit-resource").value = reservation.resource_id;
      document.getElementById("reservation-edit-date").value = reservation.date;
      document.getElementById("reservation-edit-name").value = reservation.user_name;
      const dateInput = document.getElementById("reservation-edit-date");
      dateInput.min = formatDateInput(new Date());
      const latest = new Date();
      latest.setDate(latest.getDate() + 30);
      dateInput.max = formatDateInput(latest);
      const startSelect = document.getElementById("reservation-edit-start");
      startSelect.innerHTML = ["09:00","10:00","11:00","12:00","13:00","14:00","15:00","16:00"]
        .map(time => `<option value="${time}"${time === reservation.start_time ? " selected" : ""}>${time}〜${String(Number(time.slice(0, 2)) + 1).padStart(2, "0")}:00</option>`)
        .join("");
      document.getElementById("reservation-edit-message").textContent =
        "設備・日付・開始時間・予約者名を変更できます。";
      dialog.showModal();
    }
    async function submitReservationEdit(event) {
      event.preventDefault();
      const id = document.getElementById("reservation-edit-id").value;
      const startTime = document.getElementById("reservation-edit-start").value;
      const endTime = `${String(Number(startTime.slice(0, 2)) + 1).padStart(2, "0")}:00`;
      const payload = {
        resource_id: document.getElementById("reservation-edit-resource").value,
        date: document.getElementById("reservation-edit-date").value,
        start_time: startTime,
        end_time: endTime,
        user_name: document.getElementById("reservation-edit-name").value
      };
      const message = document.getElementById("reservation-edit-message");
      try {
        const response = await fetch(`/api/reservations/${encodeURIComponent(id)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "予約を更新できませんでした。");
        document.getElementById("reservation-edit-dialog").close();
        await refreshReservations();
        await refreshReservationList();
      } catch (error) {
        message.textContent = error.message;
      }
    }
    async function deleteReservation(reservation) {
      const confirmed = window.confirm(
        `${reservation.resource_id ? "" : ""}${reservation.date} ${reservation.start_time}〜${reservation.end_time} の予約（${reservation.user_name}）を削除しますか？`
      );
      if (!confirmed) return;
      try {
        const response = await fetch(
          `/api/reservations/${encodeURIComponent(reservation.reservation_id)}`,
          { method: "DELETE" }
        );
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "予約を削除できませんでした。");
        await refreshReservations();
        await refreshReservationList();
      } catch (error) {
        document.getElementById("reservation-message").textContent = error.message;
      }
    }
    async function refreshReservationList() {
      const body = document.getElementById("reservation-list-body");
      const schedule = document.getElementById("home-week-schedule");
      if (!body && !schedule) return;
      try {
        const response = await fetch("/api/reservations/all", { cache: "no-store" });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "予約一覧を読み込めませんでした。");
        if (!Array.isArray(result.reservations)) {
          throw new Error("予約一覧の形式が正しくありません。");
        }
        if (body) renderReservationList(result.reservations, body);
        renderHomeWeekSchedule(result.reservations);
      } catch (error) {
        const message = error instanceof TypeError || error instanceof SyntaxError
          ? "予約一覧を読み込めません。サーバー接続を確認してください。"
          : error.message || "予約一覧を読み込めませんでした。";
        if (body) {
          body.innerHTML = `<tr><td colspan="6" class="hint">${escapeHTML(message)}</td></tr>`;
        }
        const weekMessage = document.getElementById("home-week-message");
        if (weekMessage) weekMessage.textContent = message;
        if (schedule) {
          schedule.replaceChildren();
        }
      }
    }
    function renderReservationList(reservations, body) {
      if (!reservations.length) {
        body.innerHTML = '<tr><td colspan="6" class="hint">予約はまだありません。</td></tr>';
        return;
      }
      const overlapIndexes = findOverlappingReservationIndexes(reservations);
      body.innerHTML = reservations.map((reservation, index) => {
        const created = new Date(reservation.created_at).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" });
        const resourceName = reservation.resource_name || reservation.resource_id;
        const isOverlap = overlapIndexes.has(index);
        return `<tr${isOverlap ? ' class="reservation-warning-row"' : ""}>
          <td>${escapeHTML(resourceName)}</td>
          <td>${escapeHTML(reservation.date)}</td>
          <td>${isOverlap ? '<span class="reservation-warning-badge" role="img" aria-label="予約時間の重なりあり">！ 重なりあり</span>' : ""}${escapeHTML(reservation.start_time)}〜${escapeHTML(reservation.end_time)}</td>
          <td>${escapeHTML(reservation.user_name)}</td>
          <td>${escapeHTML(created)}</td>
          <td><div class="reservation-actions">
            <button type="button" class="secondary" data-reservation-action="edit"
              data-reservation-id="${escapeHTML(reservation.reservation_id)}"
              data-resource-id="${escapeHTML(reservation.resource_id)}"
              data-date="${escapeHTML(reservation.date)}"
              data-start-time="${escapeHTML(reservation.start_time)}"
              data-end-time="${escapeHTML(reservation.end_time)}"
              data-user-name="${escapeHTML(reservation.user_name)}">編集</button>
            <button type="button" class="danger" data-reservation-action="delete"
              data-reservation-id="${escapeHTML(reservation.reservation_id)}"
              data-resource-id="${escapeHTML(reservation.resource_id)}"
              data-date="${escapeHTML(reservation.date)}"
              data-start-time="${escapeHTML(reservation.start_time)}"
              data-end-time="${escapeHTML(reservation.end_time)}"
              data-user-name="${escapeHTML(reservation.user_name)}">削除</button>
          </div></td>
        </tr>`;
      }).join("");
    }
    function tokyoCalendarDate(date) {
      const parts = new Intl.DateTimeFormat("en-US", {
        timeZone: "Asia/Tokyo",
        year: "numeric",
        month: "2-digit",
        day: "2-digit"
      }).formatToParts(date);
      return Object.fromEntries(parts.map(part => [part.type, part.value]));
    }
    function dateKey(date) {
      return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, "0")}-${String(date.getUTCDate()).padStart(2, "0")}`;
    }
    function parseReservationDate(value) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
      const [year, month, day] = value.split("-").map(Number);
      const date = new Date(Date.UTC(year, month - 1, day));
      return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 &&
        date.getUTCDate() === day ? date : null;
    }
    function renderHomeWeekSchedule(reservations) {
      const schedule = document.getElementById("home-week-schedule");
      const message = document.getElementById("home-week-message");
      if (!schedule || !message) return;
      const tokyoToday = tokyoCalendarDate(new Date());
      const today = new Date(Date.UTC(
        Number(tokyoToday.year), Number(tokyoToday.month) - 1, Number(tokyoToday.day)
      ));
      const weekStart = new Date(today);
      weekStart.setUTCDate(weekStart.getUTCDate() - (weekStart.getUTCDay() + 6) % 7);
      const days = Array.from({ length: 7 }, (_, index) => {
        const date = new Date(weekStart);
        date.setUTCDate(date.getUTCDate() + index);
        return { date, key: dateKey(date) };
      });
      const dates = new Set(days.map(day => day.key));
      const weekReservations = reservations.filter(reservation =>
        dates.has(reservation.date) && parseReservationDate(reservation.date)
      );
      const formatter = new Intl.DateTimeFormat("ja-JP", {
        timeZone: "UTC", weekday: "short", month: "numeric", day: "numeric"
      });
      const byDate = new Map(days.map(day => [day.key, []]));
      weekReservations.forEach(reservation => byDate.get(reservation.date).push(reservation));
      const overlapIndexes = findOverlappingReservationIndexes(reservations);
      schedule.innerHTML = days.map(({ date, key }) => {
        const entries = byDate.get(key).sort((left, right) =>
          String(left.start_time).localeCompare(String(right.start_time))
        );
        const dateLabel = formatter.format(date);
        const todayClass = key === dateKey(today) ? " today" : "";
        const isScrollable = entries.length >= 5;
        const listClass = isScrollable ? ' class="is-scrollable"' : "";
        const listTabIndex = isScrollable ? ' tabindex="0"' : "";
        const content = entries.length
          ? entries.map(reservation => {
            const originalIndex = reservations.indexOf(reservation);
            const isOverlap = overlapIndexes.has(originalIndex);
            return `<li${isOverlap ? ' class="overlap-warning" role="alert"' : ""}>${isOverlap ? '<strong>！ 重なりあり</strong><br>' : ""}<strong>${escapeHTML(reservation.start_time)}〜${escapeHTML(reservation.end_time)}</strong><br>${escapeHTML(reservation.resource_name || reservation.resource_id)}・${escapeHTML(reservation.user_name)}</li>`;
          }).join("")
          : '<li class="hint">予定なし</li>';
        return `<article class="week-day${todayClass}"><h3>${escapeHTML(dateLabel)}${key === dateKey(today) ? "（今日）" : ""}</h3><ul${listClass}${listTabIndex}>${content}</ul></article>`;
      }).join("");
      message.textContent = reservations.length
        ? weekReservations.length ? "今週の予約を表示しています。" : "今週の予約はありません。"
        : "予約はまだありません。";
    }
    async function startReservationRaceTest() {
      const resourceId = document.getElementById("reservation-resource").value;
      const selectedDate = document.getElementById("reservation-date").value;
      if (!selectedReservationTime) {
        document.getElementById("reservation-message").textContent = "先に競合を試す時間を選んでください。";
        return;
      }
      const attempts = Number(document.getElementById("race-attempts").value);
      const concurrency = Number(document.getElementById("race-concurrency").value);
      if (!Number.isInteger(attempts) || attempts < 2 || attempts > 500 ||
          !Number.isInteger(concurrency) || concurrency < 1 || concurrency > Math.min(attempts, 512)) {
        document.getElementById("reservation-message").textContent = "アクセス数と同時実行数を上限内で入力してください。";
        return;
      }
      const payload = {
        resource_id: resourceId,
        date: selectedDate,
        start_time: selectedReservationTime,
        end_time: document.querySelector(`input[name="reservation-slot"][value="${selectedReservationTime}"]`)
          ?.closest("label").querySelector("span").textContent.split("〜")[1],
        attempts,
        concurrency
      };
      const experimentId = document.getElementById("reservation-experiment").value;
      if (experimentId) payload.experiment_id = experimentId;
      await startAction("reservation-race", payload);
    }
    async function startReservationRaceQuickTest(event) {
      const button = event.currentTarget;
      document.getElementById("race-attempts").value = button.dataset.attempts;
      document.getElementById("race-concurrency").value = button.dataset.concurrency;
      await startReservationRaceTest();
    }
    function showProducts(products) {
      const body = document.getElementById("products");
      if (!products.length) {
        body.innerHTML = '<tr><td colspan="4" class="hint">この画面で登録した商品はまだありません。</td></tr>';
        return;
      }
      body.innerHTML = products.map(product => `<tr><td>${escapeHTML(product.product_name)}</td><td>¥${Number(product.price_yen).toLocaleString("ja-JP")}</td><td>${escapeHTML(new Date(product.created_at).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" }))}</td><td>${escapeHTML(product.id)}</td></tr>`).join("");
    }
    function showLoadResults(load, state) {
      const panel = document.getElementById("load-results");
      const racePanel = document.getElementById("race-results");
      if (!panel || !racePanel) return;
      const raceMode = state.action === "reservation-race";
      racePanel.hidden = !raceMode || !load;
      if (raceMode && load) {
        document.getElementById("race-progress").value =
          load.total ? load.completed / load.total * 100 : 0;
        const complete = Number(load.total) > 0 && Number(load.completed) >= Number(load.total);
        const expectedConflicts = Math.max(0, Number(load.total) - 1);
        const metric = (label, value) =>
          `<div class="metric">${escapeHTML(label)}<strong>${escapeHTML(value)}</strong></div>`;
        document.getElementById("race-metrics").innerHTML =
          metric("同時アクセス進捗", `${Number(load.completed).toLocaleString("ja-JP")} / ${Number(load.total).toLocaleString("ja-JP")}`) +
          metric("期待値", `成功 1・競合拒否 ${expectedConflicts.toLocaleString("ja-JP")}・失敗 0`) +
          metric("実測値", `成功 ${Number(load.succeeded).toLocaleString("ja-JP")}・競合拒否 ${Number(load.conflicts || 0).toLocaleString("ja-JP")}・失敗 ${Number(load.failed).toLocaleString("ja-JP")}`) +
          metric("平均応答時間", `${Number(load.average_latency_ms).toFixed(2)} ms`) +
          metric("95パーセンタイル", `${Number(load.p95_latency_ms).toFixed(2)} ms`);
        const verdict = document.getElementById("race-verdict");
        if (state.error || state.status === "failed") {
          verdict.className = "race-verdict warning";
          verdict.textContent = `テストに失敗しました: ${state.error || "完了状態を確認できません。"} 実測値とエラー詳細を確認してください。`;
        } else if (!complete) {
          verdict.className = "race-verdict";
          verdict.textContent = "測定中です。完了後に期待値と実測値を照合します。";
        } else if (load.target_reached) {
          verdict.className = "race-verdict success";
          verdict.textContent = `確認完了：予約成功1件・競合拒否${expectedConflicts.toLocaleString("ja-JP")}件。二重予約はありません（期待どおり）。`;
        } else {
          verdict.className = "race-verdict warning";
          verdict.textContent = "要確認：実測値が期待値と一致しません。予約成功・競合拒否・想定外の失敗の内訳を確認してください。";
        }
        panel.hidden = true;
        return;
      }
      panel.hidden = raceMode;
      if (!load) {
        panel.hidden = true;
        return;
      }
      panel.hidden = false;
      document.getElementById("load-progress").value = load.total ? load.completed / load.total * 100 : 0;
      const metric = (label, value) => `<div class="metric">${label}<strong>${escapeHTML(value)}</strong></div>`;
      document.getElementById("load-metrics").innerHTML =
        metric("目標RPS", Number(load.target_rps).toLocaleString("ja-JP")) +
        metric("同時実行数", Number(load.concurrency).toLocaleString("ja-JP")) +
        metric("進捗", `${load.completed} / ${load.total}`) +
        metric("成功", load.succeeded) +
        metric("失敗", load.failed) +
        metric("平均応答時間", `${Number(load.average_latency_ms).toFixed(1)} ms`) +
        metric("95パーセンタイル", load.completed === load.total ? `${Number(load.p95_latency_ms).toFixed(1)} ms` : "計測中") +
        metric("実測成功RPS", `${Number(load.successful_requests_per_second).toFixed(1)} 件/秒`) +
        metric("目標判定", load.completed === load.total ? (load.target_reached ? "達成" : "未達") : "計測中");
    }
    function showLoadTestRunning(state) {
      const banner = document.getElementById("load-test-running");
      const raceMode = state.action === "reservation-race";
      const running = state.running && (state.action === "load-test" || raceMode);
      banner.hidden = !running;
      banner.querySelector("strong").textContent = raceMode ? "予約競合テスト実行中" : "負荷テスト実行中";
      if (!running) return;
      const load = state.load_test;
      if (!load) {
        document.getElementById("load-test-running-detail").textContent = "開始しています…";
        return;
      }
      document.getElementById("load-test-running-detail").textContent = raceMode
        ? `${Number(load.completed).toLocaleString("ja-JP")} / ${Number(load.total).toLocaleString("ja-JP")} 件完了・予約成功 ${Number(load.succeeded).toLocaleString("ja-JP")} 件・競合拒否 ${Number(load.conflicts || 0).toLocaleString("ja-JP")} 件`
        : `${Number(load.completed).toLocaleString("ja-JP")} / ${Number(load.total).toLocaleString("ja-JP")} 件完了・成功 ${Number(load.succeeded).toLocaleString("ja-JP")} 件・実測 ${Number(load.successful_requests_per_second).toFixed(1)} 件/秒`;
    }
    function updateRequestTotal() {
      const targetRps = Number(document.getElementById("load-target-rps").value) || 0;
      document.getElementById("request-total").textContent =
        `1秒分として ${targetRps.toLocaleString("ja-JP")} 件を送信し、完了時間から実測RPSを判定します。`;
    }
    function formatBytes(value) {
      const bytes = Math.max(0, Number(value) || 0);
      const units = ["B", "KB", "MB", "GB", "TB"];
      let size = bytes;
      let unit = 0;
      while (size >= 1024 && unit < units.length - 1) {
        size /= 1024;
        unit++;
      }
      if (unit === 0) return `${bytes.toLocaleString("ja-JP")} B`;
      return `${bytes.toLocaleString("ja-JP")} B (${size.toFixed(2)} ${units[unit]})`;
    }
    async function loadHistory(offset = historyOffset, showLatestDetail = false) {
      if (!document.getElementById("load-history")) return;
      const requestId = ++historyRequestId;
      const caption = document.getElementById("history-caption");
      try {
        const response = await fetch(`/api/load-tests?limit=${historyPageSize}&offset=${offset}`, { cache: "no-store" });
        const page = await response.json();
        if (!response.ok) throw new Error(page.error || "履歴を読み込めませんでした。");
        if (requestId !== historyRequestId) return;
        historyOffset = page.offset;
        const first = page.total === 0 ? 0 : page.offset + 1;
        const last = page.offset + page.results.length;
        caption.textContent = `全${page.total.toLocaleString("ja-JP")}件中 ${first}〜${last}件を表示。レポート: ${page.report_path}`;
        const storageMetric = (label, bytes) =>
          `<div class="metric">${escapeHTML(label)}<strong>${escapeHTML(formatBytes(bytes))}</strong></div>`;
        document.getElementById("history-storage").innerHTML =
          storageMetric("履歴Markdown", page.storage.history_markdown_bytes) +
          storageMetric("履歴インデックス (JSON)", page.storage.history_index_bytes) +
          storageMetric("リクエスト明細レポート", page.storage.detail_reports_bytes) +
          storageMetric("DynamoDB Local DB", page.storage.database_bytes) +
          storageMetric("合計容量", page.storage.total_bytes);
        const body = document.getElementById("load-history");
        if (!page.results.length) {
          body.innerHTML = '<tr><td colspan="8" class="hint">履歴はまだありません。</td></tr>';
        } else {
          body.innerHTML = page.results.map(result => {
            const timestamp = new Date(result.recorded_at).toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" });
            const outcome = result.target_reached ? "目標達成" : "目標未達";
            const delta = Number(result.database_size_delta_bytes);
            const deltaText = `${delta >= 0 ? "+" : "−"}${formatBytes(Math.abs(delta))}`;
            const detailsButton = result.detail_report_id
              ? `<button type="button" class="secondary detail-report-button" data-report-id="${escapeHTML(result.detail_report_id)}">表示</button>`
              : '<span class="hint">明細なし</span>';
            return `<tr><td>${escapeHTML(timestamp)}</td><td>${outcome}</td><td>${Number(result.target_rps).toLocaleString("ja-JP")} / ${Number(result.successful_requests_per_second).toFixed(1)}</td><td>${Number(result.succeeded).toLocaleString("ja-JP")} / ${Number(result.failed).toLocaleString("ja-JP")}</td><td>${Number(result.elapsed_seconds).toFixed(2)} 秒</td><td>${Number(result.average_latency_ms).toFixed(1)} / ${Number(result.p95_latency_ms).toFixed(1)} ms</td><td>${escapeHTML(deltaText)}</td><td>${detailsButton}</td></tr>`;
          }).join("");
        }
        document.getElementById("history-page").textContent =
          `${page.total.toLocaleString("ja-JP")}件中 ${first}〜${last}件`;
        historyHasPrevious = page.has_previous;
        historyHasNext = page.has_next;
        document.getElementById("history-prev").disabled = appRunning || !historyHasPrevious;
        document.getElementById("history-next").disabled = appRunning || !historyHasNext;
        if (showLatestDetail && page.results[0]?.detail_report_id) {
          await showDetailReport(page.results[0].detail_report_id);
        }
      } catch (error) {
        caption.textContent = error.message;
      }
    }
    async function showDetailReport(reportId) {
      const panel = document.getElementById("detail-report-panel");
      const message = document.getElementById("detail-report-message");
      const preview = document.getElementById("detail-report-preview");
      const download = document.getElementById("download-detail-report");
      panel.hidden = false;
      message.textContent = "詳細レポートを読み込んでいます…";
      download.hidden = true;
      preview.textContent = "";
      try {
        const reportUrl = `/api/load-tests/${encodeURIComponent(reportId)}/report`;
        const response = await fetch(reportUrl, { cache: "no-store" });
        const report = await response.text();
        if (!response.ok) {
          let error = report;
          try { error = JSON.parse(report).error || error; } catch {}
          throw new Error(error);
        }
        preview.textContent = report;
        message.textContent = "この実行の全リクエスト（成功・失敗）を表示しています。領域内をスクロールできます。";
        download.href = `${reportUrl}?download=1`;
        download.hidden = false;
      } catch (error) {
        message.textContent = error.message;
      }
    }
    async function submitProduct(event) {
      event.preventDefault();
      const message = document.getElementById("product-message");
      message.textContent = "";
      try {
        const response = await fetch("/api/products", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            product_name: document.getElementById("product-name").value,
            price_yen: Number(document.getElementById("product-price").value)
          })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "商品を登録できませんでした。");
        message.textContent = `登録しました。IDと登録日時を自動で設定しました。`;
        await refresh();
      } catch (error) {
        message.textContent = error.message;
      }
    }
    async function startLoadTest() {
      const productName = document.getElementById("product-name").value;
      const priceValue = document.getElementById("product-price").value;
      if (!document.getElementById("product-form").reportValidity()) return;
      const targetRps = Number(document.getElementById("load-target-rps").value);
      const concurrency = Number(document.getElementById("load-concurrency").value);
      if (!Number.isInteger(targetRps) || targetRps < 1 || targetRps > 10000 ||
          !Number.isInteger(concurrency) || concurrency < 1 || concurrency > 512) {
        document.getElementById("product-message").textContent = "目標RPSと同時実行数を上限内で入力してください。";
        return;
      }
      const payload = {
        product_name: productName,
        price_yen: Number(priceValue),
        target_rps: targetRps,
        concurrency
      };
      const experimentId = document.getElementById("load-experiment").value;
      if (experimentId) payload.experiment_id = experimentId;
      await startAction("load-test", payload);
    }
    async function startMigrationAction(action) {
      const experimentId = document.getElementById("migration-experiment").value;
      await startAction(action, experimentId ? { experiment_id: experimentId } : null);
    }
    async function startReservationMigrationAction(action) {
      const experimentId = document.getElementById("reservation-migration-experiment").value;
      await startAction(action, experimentId ? { experiment_id: experimentId } : null);
    }
    async function refresh() {
      try {
        const response = await fetch("/api/status", { cache: "no-store" });
        const state = await response.json();
        const local = document.getElementById("local-status");
        if (local) {
          local.className = `badge ${state.dynamodb_local}`;
          local.lastElementChild.textContent = `DynamoDB Local: ${state.dynamodb_local === "online" ? "起動中" : "停止中"}`;
        }
        const source = document.getElementById("source-status");
        if (source) {
          source.className = `badge ${state.source_exists ? "online" : "offline"}`;
          source.lastElementChild.textContent = `SQLiteサンプル: ${state.source_exists ? "あり" : "未作成"}`;
        }
        const go = document.getElementById("go-status");
        if (go) {
          go.className = `badge ${state.go_available ? "online" : "offline"}`;
          go.lastElementChild.textContent = `Go: ${state.go_available ? "利用可能" : "未インストール"}`;
        }
        appRunning = state.running;
        const runStatus = document.getElementById("run-status");
        if (runStatus) {
          runStatus.textContent = `処理: ${{running: "実行中", succeeded: "完了", partial: "失敗ありで完了", failed: "失敗", idle: "待機中"}[state.status] || "実行中"}`;
        }
        document.querySelectorAll("button").forEach(button => button.disabled = state.running);
        const seedButton = document.getElementById("seed");
        if (seedButton) {
          seedButton.disabled = state.running || state.source_exists;
          seedButton.textContent = state.source_exists
            ? "① サンプルデータ準備済み"
            : "① サンプルデータを準備";
        }
        const reservationSeedButton = document.getElementById("reservation-seed");
        if (reservationSeedButton) {
          reservationSeedButton.disabled = state.running || state.reservation_source_exists;
          reservationSeedButton.textContent = state.reservation_source_exists
            ? "① 予約サンプル台帳準備済み"
            : "① 予約サンプル台帳を準備";
        }
        const loadButton = document.getElementById("load-button");
        if (loadButton) loadButton.disabled = state.running || !state.go_available;
        const raceButton = document.getElementById("race-button");
        if (raceButton) raceButton.disabled = state.running || !state.go_available;
        const raceQuickButton = document.getElementById("race-quick-button");
        if (raceQuickButton) raceQuickButton.disabled = state.running || !state.go_available;
        const historyPrevious = document.getElementById("history-prev");
        if (historyPrevious) historyPrevious.disabled = state.running || !historyHasPrevious;
        const historyNext = document.getElementById("history-next");
        if (historyNext) historyNext.disabled = state.running || !historyHasNext;
        const steps = document.getElementById("steps");
        if (steps) {
          steps.innerHTML = state.steps.map(step => `<li class="step ${step.status}"><span class="number">${step.status === "complete" ? "✓" : step.id === state.current_step ? "…" : "·"}</span><div><h3>${escapeHTML(step.title)}</h3><p>${escapeHTML(step.description)}</p></div><span class="step-status">${labels[step.status]}</span></li>`).join("");
        }
        const summary = document.getElementById("summary");
        if (summary) summary.innerHTML = renderSummary(state.summary);
        showLoadResults(state.load_test, state);
        showLoadTestRunning(state);
        if (document.getElementById("products")) showProducts(state.recent_products || []);
        const error = document.getElementById("error");
        error.textContent = state.error || "";
        error.hidden = !state.error;
        const logs = document.getElementById("logs");
        if (logs) logs.textContent = state.logs.length ? state.logs.join("\n") : "まだ実行していません。";
        if (document.getElementById("load-history") &&
            (!historyLoaded || (wasRunning && !state.running && state.action === "load-test"))) {
          historyLoaded = true;
          loadHistory(0, true);
        }
        if (!experimentsLoaded || state.running || (experimentRunPendingRefresh && !state.running)) {
          experimentRunPendingRefresh = false;
          loadExperiments();
        }
        if (!state.running) activeExperimentId = null;
        updateReservationSubmit();
        if (!state.running && document.body.dataset.page === "reservations" &&
            Date.now() - lastReservationRefresh >= 2000) {
          refreshReservations();
        }
        wasRunning = state.running;
      } catch {
        const runStatus = document.getElementById("run-status");
        if (runStatus) runStatus.textContent = "画面サーバーとの接続が切れました";
      }
    }
    const addListener = (id, eventName, handler) => {
      const element = document.getElementById(id);
      if (element) element.addEventListener(eventName, handler);
    };
    if (experimentCreateContext) {
      const activity = document.getElementById("experiment-activity");
      if (activity) {
        activity.value = experimentCreateContext.activity;
        activity.disabled = true;
      }
      const contextMessage = document.getElementById("experiment-create-context");
      if (contextMessage) {
        contextMessage.textContent = `保存後、元の画面の「${experimentCreateContext.selector}」欄へ戻ります。ノート種別は遷移元に合わせています。`;
        contextMessage.hidden = false;
      }
    }
    refresh();
    if (document.getElementById("reservation-list-body") ||
        document.getElementById("home-week-schedule")) refreshReservationList();
    if (document.getElementById("home-week-schedule")) {
      setInterval(refreshReservationList, 30000);
    }
    setInterval(refresh, 1000);
    addListener("product-form", "submit", submitProduct);
    addListener("experiment-form", "submit", createExperiment);
    addListener("experiment-list", "click", event => {
      if (event.target instanceof Element) {
        const button = event.target.closest(".save-experiment-reflection");
        if (button) saveExperimentReflection(button);
      }
    });
    addListener("load-target-rps", "input", updateRequestTotal);
    addListener("reservation-resource", "change", () => {
      selectedReservationTime = null;
      refreshReservations();
    });
    addListener("reservation-date", "change", () => {
      selectedReservationTime = null;
      refreshReservations();
    });
    addListener("reservation-name", "input", updateReservationSubmit);
    addListener("reservation-submit", "click", submitReservation);
    addListener("reservation-edit-cancel", "click", () => {
      document.getElementById("reservation-edit-dialog").close();
    });
    addListener("reservation-edit-form", "submit", submitReservationEdit);
    addListener("reservation-list-body", "click", event => {
      const button = event.target.closest("[data-reservation-action]");
      if (!button) return;
      const reservation = {
        reservation_id: button.dataset.reservationId,
        resource_id: button.dataset.resourceId,
        date: button.dataset.date,
        start_time: button.dataset.startTime,
        end_time: button.dataset.endTime,
        user_name: button.dataset.userName
      };
      if (button.dataset.reservationAction === "edit") openReservationEdit(reservation);
      if (button.dataset.reservationAction === "delete") deleteReservation(reservation);
    });
    addListener("race-button", "click", startReservationRaceTest);
    addListener("race-quick-button", "click", startReservationRaceQuickTest);
    addListener("reservation-seed", "click", () =>
      startReservationMigrationAction("reservation-seed"));
    addListener("reservation-dry-run", "click", () =>
      startReservationMigrationAction("reservation-dry-run"));
    addListener("reservation-migrate", "click", () =>
      startReservationMigrationAction("reservation-migrate"));
    addListener("history-prev", "click", () =>
      loadHistory(Math.max(0, historyOffset - historyPageSize)));
    addListener("history-next", "click", () =>
      loadHistory(historyOffset + historyPageSize));
    addListener("load-history", "click", event => {
      const button = event.target.closest(".detail-report-button");
      if (button) showDetailReport(button.dataset.reportId);
    });
    const formatDateInput = value => {
      const year = value.getFullYear();
      const month = String(value.getMonth() + 1).padStart(2, "0");
      const day = String(value.getDate()).padStart(2, "0");
      return `${year}-${month}-${day}`;
    };
    const today = new Date();
    const latestBookableDate = new Date(today);
    latestBookableDate.setDate(latestBookableDate.getDate() + 30);
    const reservationDate = document.getElementById("reservation-date");
    if (reservationDate) {
      reservationDate.min = formatDateInput(today);
      reservationDate.max = formatDateInput(latestBookableDate);
      reservationDate.value = formatDateInput(today);
      refreshReservations();
    }
