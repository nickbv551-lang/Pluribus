"use strict";

(() => {
  const labels = {
    A1: "Взять ресурс", A2: "Отдать ресурс", A3: "Создать ресурс",
    B1: "Взять информацию", B2: "Отдать информацию", B3: "Создать информацию",
    C1: "Взять состояние", C2: "Отдать состояние", C3: "Создать состояние",
  };
  const actions = {
    start: "Запустил бота",
    joined: "Добавил контакт",
    sent: "Отправил пинг",
    published: "Оставил активный пинг",
    closed: "Закрыл активный пинг",
    viewed: "Открыл пинг",
    accepted: "Принял пинг",
    declined: "Отклонил пинг",
    details: "Запросил подробности",
  };
  const types = {text: "Текст", voice: "Голосовое", video: "Видео"};
  const activityTable = get("activity-events");
  const fileInput = get("welcome-photo");
  const removeInput = get("welcome-remove");
  const dateFormat = new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short"});
  let opened = false;
  let selected = new URLSearchParams();
  let cursor = null;
  let eventCount = 0;

  function showMessage(id, message, error = false) {
    const el = get(id);
    el.hidden = !message;
    el.textContent = message;
    el.dataset.state = error ? "error" : "success";
  }

  function setWelcome(current) {
    get("welcome-text").value = current.text;
    fileInput.value = "";
    removeInput.checked = false;
    get("welcome-remove-label").hidden = !current.hasPhoto;
    get("welcome-photo-info").textContent = current.hasPhoto ? "Фото сохранено" : "Фото пока нет";
    get("welcome-save").disabled = get("welcome-preview").disabled = false;
  }

  async function editWelcome(preview) {
    if (!get("welcome-form").reportValidity()) return;
    const save = get("welcome-save");
    const previewButton = get("welcome-preview");
    save.disabled = previewButton.disabled = true;
    showMessage("welcome-message", preview ? "Отправляю предпросмотр…" : "Сохраняю приветствие…");
    try {
      const body = new FormData();
      body.set("text", get("welcome-text").value);
      if (fileInput.files[0]) {
        const photo = fileInput.files[0];
        if (photo.size > 5 * 1024 * 1024) throw new Error("Фото должно быть меньше 5 МБ.");
        body.set("photo", photo);
      } else if (removeInput.checked) {
        body.set("remove", "1");
      }
      const current = await api(preview ? "/admin/welcome/preview" : "/admin/welcome", "POST", body);
      if (!preview) setWelcome(current);
      showMessage("welcome-message", preview ? "Предпросмотр отправлен в чат с ботом." : "Приветствие сохранено.");
    } catch (error) {
      showMessage("welcome-message", error.message, true);
    } finally {
      save.disabled = previewButton.disabled = false;
    }
  }

  function day(id, end = false) {
    const value = get(id).value;
    if (!value) return "";
    const date = new Date(value + "T00:00:00");
    if (end) date.setDate(date.getDate() + 1);
    return String(Math.floor(date.getTime() / 1000));
  }

  function filters() {
    const start = day("activity-start");
    const end = day("activity-end", true);
    if (start && end && Number(start) >= Number(end)) {
      throw new Error("Дата окончания должна быть не раньше начала.");
    }
    return new URLSearchParams({user: get("activity-user").value, cell: get("activity-cell").value, start, end});
  }

  function getPage(query, before) {
    const params = new URLSearchParams(query);
    if (before !== null) params.set("before", before);
    return api("/admin/activity?" + params);
  }

  function account(row) {
    return row.name + (row.username ? " (@" + row.username + ")" : "");
  }

  function appendEvents(events) {
    for (const event of events) {
      const row = activityTable.insertRow();
      const fields = [
        dateFormat.format(event.happened_at * 1000), account(event) + " · " + event.user_id,
        actions[event.action] || event.action, event.ping_id ? "№" + event.ping_id + " · " + event.author_name : "—",
        event.cell ? event.cell + " · " + labels[event.cell] : "—", types[event.kind] || "—",
      ];
      for (const value of fields) row.insertCell().textContent = value;
    }
  }

  function showSummary(page) {
    const byCell = Object.fromEntries(page.cells.map(({cell, count}) => [cell, count]));
    const cells = get("activity-cells");
    cells.replaceChildren();
    for (const [cell, description] of Object.entries(labels)) {
      const item = document.createElement("div");
      const title = document.createElement("span");
      const count = document.createElement("strong");
      title.textContent = cell + " · " + description;
      count.textContent = byCell[cell] || 0;
      item.append(title, count);
      cells.append(item);
    }
    const sorted = [...page.cells].sort((a, b) => b.count - a.count);
    const withCount = (count) => sorted.filter((row) => row.count === count).map((row) => row.cell).join(", ");
    const frequency = get("activity-frequency");
    frequency.textContent = sorted.length
      ? "Чаще всего — " + withCount(sorted[0].count) + ". Реже всего среди отправленных — " +
        withCount(sorted.at(-1).count) + "."
      : "По этим фильтрам отправленных пингов пока нет.";
    const authors = get("activity-authors");
    authors.replaceChildren();
    for (const author of page.authors) {
      const item = document.createElement("li");
      item.textContent = account(author) + " · " + author.count;
      authors.append(item);
    }
    if (!page.authors.length) {
      const empty = document.createElement("li");
      empty.textContent = "Пока нет отправителей.";
      authors.append(empty);
    }
  }

  function setActivityBusy(busy) {
    get("activity-apply").disabled = busy;
    get("activity-more").disabled = busy;
    get("activity-export").disabled = busy || eventCount === 0;
  }

  async function showActivity(first) {
    setActivityBusy(true);
    showMessage("activity-message", "");
    try {
      const query = first ? filters() : selected;
      const page = await getPage(query, first ? null : cursor);
      if (first) {
        selected = query;
        eventCount = 0;
        activityTable.replaceChildren();
        showSummary(page);
      }
      appendEvents(page.events);
      eventCount += page.events.length;
      cursor = page.next;
      get("activity-more").hidden = cursor === null;
      get("activity-empty").hidden = eventCount > 0;
    } catch (error) {
      showMessage("activity-message", error.message, true);
    } finally {
      setActivityBusy(false);
    }
  }

  function csvField(value) {
    const text = String(value ?? "");
    const safe = /^[\s]*[=+@-]/.test(text) || /^[\t\r\n]/.test(text) ? "'" + text : text;
    return '"' + safe.replaceAll('"', '""') + '"';
  }

  async function exportActivity() {
    setActivityBusy(true);
    showMessage("activity-message", "");
    try {
      const fields = ["Время UTC", "ID участника", "Имя", "Username", "Действие", "Пинг", "ID автора", "Ячейка", "Тип"];
      const lines = [fields.map(csvField).join(",")];
      let before = null;
      do {
        const page = await getPage(selected, before);
        for (const row of page.events) {
          const record = [
            new Date(row.happened_at * 1000).toISOString(), row.user_id, row.name, row.username,
            actions[row.action] || row.action, row.ping_id, row.author_id, row.cell, types[row.kind],
          ];
          lines.push(record.map(csvField).join(","));
        }
        before = page.next;
      } while (before !== null);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob(["\ufeff", lines.join("\r\n")], {type: "text/csv;charset=utf-8"}));
      link.download = "pluribus-activity.csv";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) {
      showMessage("activity-message", error.message, true);
    } finally {
      setActivityBusy(false);
    }
  }

  for (const [cell, title] of Object.entries(labels)) {
    get("activity-cell").append(new Option(cell + " · " + title, cell));
  }
  get("welcome-form").addEventListener("submit", (event) => {
    event.preventDefault();
    editWelcome(false);
  });
  get("welcome-preview").addEventListener("click", () => editWelcome(true));
  fileInput.addEventListener("change", () => { if (fileInput.files.length) removeInput.checked = false; });
  removeInput.addEventListener("change", () => { if (removeInput.checked) fileInput.value = ""; });
  get("activity-filters").addEventListener("submit", (event) => {
    event.preventDefault();
    showActivity(true);
  });
  get("activity-more").addEventListener("click", () => showActivity(false));
  get("activity-export").addEventListener("click", exportActivity);
  document.addEventListener("pluribus:admin-open", () => {
    if (opened) return;
    opened = true;
    get("admin-tools").hidden = false;
    api("/admin/welcome").then(setWelcome).catch((error) => showMessage("welcome-message", error.message, true));
    showActivity(true);
  });
  document.addEventListener("pluribus:admin-close", () => {
    opened = false;
    get("admin-tools").hidden = true;
  });
})();
