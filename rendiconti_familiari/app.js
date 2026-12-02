"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const moneyFormat = new Intl.NumberFormat("it-IT", { style: "currency", currency: "EUR" });
const monthFormat = new Intl.DateTimeFormat("it-IT", { month: "long", year: "numeric" });
const dateFormat = new Intl.DateTimeFormat("it-IT", { day: "2-digit", month: "2-digit", year: "numeric" });
const today = () => {
  const pieces = new Intl.DateTimeFormat("it-IT", {
    timeZone: "Europe/Rome", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts();
  const part = name => pieces.find(piece => piece.type === name).value;
  return [part("year"), part("month"), part("day")].join("-");
};
const money = cents => moneyFormat.format(cents / 100);
const dayLabel = day => dateFormat.format(new Date(day + "T12:00:00"));
const monthLabel = month => monthFormat.format(new Date(month + "-01T12:00:00"));
const monthInput = $("#month");
const editor = $("#editor");
const entryForm = $("#entry-form");
const peopleDialog = $("#people-dialog");
const bankDialog = $("#bank-dialog");
const printDialog = $("#print-dialog");
const statsForm = $("#stats-form");
const createActions = ["#new-expense", "#new-payment", "#bank-open", "#bank-upload", "#people-open", "#print-open"];
let month = today().slice(0, 7);
let data = { people: [], expenses: [], payments: [], credits: [], months: [], arrears: [] };
let loadVersion = 0;
let entry = null;
let personID = null;
let activeView = "ledger";
let statsVersion = 0;
let printing = false;
const selectedMovements = new Set();
const movementDialog = $("#movement-dialog");
const movementForm = $("#movement-form");
let movementAction = null;
let savingMovement = false;
let bankSaving = false;
let allocationVersion = 0;
let allocationRows = [];

function element(tag, value, className) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (className) item.className = className;
  return item;
}

function button(label, action, className = "plain") {
  const item = element("button", label, className);
  item.type = "button";
  item.addEventListener("click", action);
  return item;
}

function option(value, label) {
  return new Option(label, value);
}

async function api(endpoint, payload) {
  const settings = payload === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Rendiconti": "1" },
    body: JSON.stringify(payload),
  };
  const response = await fetch("./api/" + endpoint, { ...settings, cache: "no-store" });
  if (!(response.headers.get("Content-Type") || "").includes("application/json")) {
    throw new Error("Il sito non risponde. Riaprilo da Home Assistant.");
  }
  const body = await response.json();
  if (!response.ok) {
    throw new Error(body.error || "Operazione non riuscita.");
  }
  return body;
}

function showMessage(item, message) {
  item.textContent = message;
  item.hidden = !message;
}

function total(items) {
  return items.reduce((sum, item) => sum + item.cents, 0);
}

function personName(id) {
  return data.people.find(person => person.id === id)?.name || "";
}

function summarize(personID) {
  const shares = data.expenses.flatMap(expense => expense.shares).filter(share => share.person_id === personID);
  const payments = data.credits.filter(payment => payment.person_id === personID);
  const owed = total(shares);
  const received = total(payments);
  return { owed, received, balance: owed - received };
}

function balanceLabel(balance) {
  if (balance < 0) return "Eccedenza";
  return "Residuo";
}

function field(parent, label, value, className) {
  const row = element("div", undefined, className);
  row.append(element("dt", label), element("dd", value));
  parent.append(row);
}

function record(heading, subtitle, value, edit, actionLabel = "Modifica") {
  const item = element("li");
  const detail = element("div", undefined, "record-detail");
  detail.append(element("strong", heading), element("span", subtitle, "hint"));
  const actions = element("div", undefined, "record-action");
  actions.append(element("strong", value), button(actionLabel, edit));
  item.append(detail, actions);
  return item;
}

function pendingFuel(expense) {
  const item = element("li");
  const detail = element("div", undefined, "record-detail");
  detail.append(element("strong", expense.description), element("span",
    dayLabel(expense.day) + " · Saldato in anticipo · " + money(expense.cents), "hint"));
  const label = element("label", "Chi ha pagato? ");
  const select = element("select");
  select.append(option("", "Seleziona persona"), ...data.people.map(p => option(p.id,p.name)));
  label.append(select);
  const save = button("Attribuisci pagatore", async () => {
    save.disabled = true;
    try {
      await api("fuel/payer", {id:expense.id, person_id:Number(select.value)});
      await refresh();
    } catch (error) {
      showMessage($("#notice"), error.message);
      save.disabled = false;
    }
  });
  save.disabled = true;
  select.onchange = () => {save.disabled = !select.value;};
  item.append(detail,label,save);
  return item;
}

function draw() {
  $("#period").textContent = monthLabel(month);
  monthInput.value = month;
  $("#history").replaceChildren(option("", "Archivio"),
    ...data.months.map(value => option(value, monthLabel(value))));
  const owed = total(data.expenses);
  const received = total(data.credits);
  const summaries = data.people.map(person => ({ ...person, ...summarize(person.id) }));
  const remaining = summaries.reduce((sum, person) => sum + Math.max(person.balance, 0), 0);
  const arrears = total(data.arrears);
  const totals = element("dl");
  field(totals, "Spese anticipate", money(owed));
  field(totals, "Versato sul mese", money(received));
  field(totals, "Residuo del mese", money(remaining));
  field(totals, "Arretrati", money(arrears));
  field(totals, "Totale da ricevere", money(remaining + arrears), "highlight");
  $("#totals").replaceChildren(totals);

  $("#balances").replaceChildren(...summaries.map(person => {
    const past = total(data.arrears.filter(item => item.person_id === person.id));
    const row = element("tr");
    const name = element("th", person.name);
    name.scope = "row";
    const action = element("td");
    action.append(button("Registra versamento", () => openEntry("payment", { person_id: person.id })));
    row.append(name, element("td", money(person.owed)), element("td", money(person.received)),
      element("td", person.balance < 0 ? money(-person.balance) + " di eccedenza" : money(person.balance)),
      element("td", money(past)), element("td", money(Math.max(person.balance, 0) + past), "balance-due"), action);
    return row;
  }));
  $("#arrears").hidden = !data.arrears.length;
  $("#arrears-list").replaceChildren(...data.arrears.map(item => {
    const row = record(personName(item.person_id), monthLabel(item.month), money(item.cents),
      () => openEntry("payment", { person_id: item.person_id, cents: item.cents, arrears_target: item.month }), "Registra versamento");
    $(".record-action", row).append(button("Apri mese", () => setMonth(item.month)));
    return row;
  }));
  $("#expenses").replaceChildren(...(data.expenses.length ? data.expenses.map(expense =>
    expense.pending_cents ? pendingFuel(expense) : record(expense.description, [
      dayLabel(expense.day),
      ...expense.shares.map(share => personName(share.person_id) + " " + money(share.cents)),
    ].join(" · "), money(expense.cents), () => openEntry("expense", expense)))
    : [element("li", "Nessuna spesa in questo mese.", "empty")]));
  $("#payments").replaceChildren(...(data.payments.length ? data.payments.map(payment =>
    record(personName(payment.person_id), [
      dayLabel(payment.day), payment.note, ...payment.allocations.map(part =>
        "Saldo " + monthLabel(part.month) + " " + money(part.cents)),
    ].filter(Boolean).join(" · "), money(payment.cents), () => openEntry("payment", payment)))
    : [element("li", "Nessun versamento in questo mese.", "empty")]));
  const laterCredits = data.credits.filter(credit => credit.recorded_month !== month);
  $("#later-payments-heading").hidden = $("#later-payments").hidden = !laterCredits.length;
  $("#later-payments").replaceChildren(...laterCredits.map(credit =>
    record(personName(credit.person_id), [dayLabel(credit.day), credit.note].filter(Boolean).join(" · "),
      money(credit.cents), () => setMonth(credit.recorded_month), "Apri versamento")));

  drawMovements();
  personOptions(statsForm.elements.person);
}

async function refresh() {
  const version = ++loadVersion;
  createActions.forEach(selector => { $(selector).disabled = true; });
  try {
    const fresh = await api("month?month=" + encodeURIComponent(month));
    if (version !== loadVersion) return false;
    data = fresh;
    selectedMovements.clear();
    draw();
    createActions.forEach(selector => { $(selector).disabled = false; });
    if (activeView === "stats") loadStats();
    return true;
  } catch (error) {
    if (version === loadVersion) {
      showMessage($("#notice"), error.message);
    }
    return false;
  }
}

function setMonth(value) {
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(value) || value.startsWith("0000")) return;
  month = value;
  $("#period").textContent = monthLabel(month);
  monthInput.value = month;
  showMessage($("#notice"), "");
  refresh();
}

function moveMonth(change) {
  const [year, part] = month.split("-").map(Number);
  const index = year * 12 + part - 1 + change;
  const value = Math.floor(index / 12).toString().padStart(4, "0") + "-" +
    (index % 12 + 1).toString().padStart(2, "0");
  setMonth(value);
}

function openEntry(kind, item = {}) {
  entry = { kind, item };
  const form = entryForm.elements;
  const expense = kind === "expense";
  const recordedMovement = Boolean(item.source_key || item.key);
  const target = item.key ? item.day.slice(0, 7) : month;
  $("#entry-title").textContent = expense ? (item.id ? "Modifica spesa" : "Aggiungi spesa")
    : (item.id ? "Modifica versamento" : "Registra versamento");
  $("#entry-day-label span").textContent = expense ? "Data della spesa" : "Data del versamento";
  $("#entry-text-label span").textContent = expense ? "Descrizione" : "Nota (facoltativa)";
  form.month.value = target;
  form.day.value = item.day || (expense && month !== today().slice(0, 7) ? month + "-01" : today());
  form.amount.value = item.cents && item.cents <= 99999999
    ? (item.cents / 100).toFixed(2).replace(".", ",") : "";
  form.description.value = expense ? item.description || "" : item.note || "";
  form.description.required = expense;
  form.description.readOnly = expense && Boolean(item.key);
  form.month.readOnly = Boolean(item.key);
  form.day.readOnly = recordedMovement && (!expense || Boolean(item.key));
  form.amount.readOnly = form.day.readOnly;
  $("#share-field").hidden = !expense;
  $("#payment-person").hidden = expense;
  const selected = item.shares?.map(share => share.person_id) || [1, 2];
  $("#share-options").replaceChildren(...data.people.map(person => {
    const label = element("label", undefined, "choice");
    const check = element("input");
    Object.assign(check, { type: "checkbox", name: "share", value: person.id, checked: selected.includes(person.id) });
    label.append(check, document.createTextNode(person.name));
    return label;
  }));
  form.person.replaceChildren(...(item.key && !expense ? [option("", "Seleziona la persona")] : []),
    ...data.people.map(person => option(person.id, person.name)));
  form.person.required = !expense;
  if (item.person_id) form.person.value = item.person_id;
  $("#entry-delete").hidden = !item.id;
  showMessage($(".form-error", entryForm), "");
  $("#payment-destination").hidden = true;
  form.arrears_target.required = false;
  form.arrears_target.replaceChildren(option("current", "Mese del versamento"));
  editor.showModal();
  if (!expense) loadAllocationChoices(item.arrears_target || (item.id ? "current" : ""));
}

function drawAllocationNote() {
  const { person, arrears_target, amount } = entryForm.elements;
  const applicable = allocationRows.filter(row => row.person_id === Number(person.value) &&
    (arrears_target.value === "all" || row.month === arrears_target.value));
  let description = "";
  if (arrears_target.value && applicable.length) {
    try {
      const cents = parseCents(amount.value);
      const excess = cents - total(applicable);
      const oldest = applicable[0];
      description = arrears_target.value === "all"
        ? "Il versamento parte da " + monthLabel(oldest.month) + ". " : "";
      if (excess > 0) description += money(excess) + " resta imputato al mese del versamento.";
    } catch {
      if (arrears_target.value === "all") description = "Si parte dal mese meno recente.";
    }
  }
  showMessage($("#allocation-note"), description);
}

async function loadAllocationChoices(preferred = entryForm.elements.arrears_target.value) {
  const version = ++allocationVersion;
  const { month: period, person, arrears_target: allocation } = entryForm.elements;
  const submit = $('button[type="submit"]', entryForm);
  const item = entry.item;
  allocationRows = [];
  if (!period.value) return;
  submit.disabled = true;
  showMessage($(".form-error", entryForm), "");
  try {
    const useDisplayedMonth = period.value === month && !item.id;
    const balances = useDisplayedMonth ? data.arrears : await api("arrears?month=" +
      encodeURIComponent(period.value) + (item.id ? "&exclude=" + item.id : ""));
    if (version !== allocationVersion || !editor.open) return;
    allocationRows = balances;
    const matching = allocationRows.filter(row => row.person_id === Number(person.value));
    const choices = [option("current", "Mese del versamento")];
    if (matching.length) {
      choices.push(option("all", "Arretrati, dal mese più vecchio (" + money(total(matching)) + ")"));
      choices.push(...matching.map(row => option(row.month, monthLabel(row.month) + " (" + money(row.cents) + ")")));
    }
    const unchangedTarget = preferred && preferred === item.arrears_target &&
      Number(person.value) === item.person_id && period.value === month;
    if (unchangedTarget && !choices.some(choice => choice.value === preferred)) {
      choices.push(option(preferred, "Imputazione già registrata"));
    }
    const hasChoice = choices.length > 1;
    allocation.required = hasChoice;
    if (hasChoice) choices.unshift(option("", "Scegli la destinazione"));
    allocation.replaceChildren(...choices);
    allocation.value = choices.some(choice => choice.value === preferred) ? preferred : choices[0].value;
    $("#payment-destination").hidden = !hasChoice;
    drawAllocationNote();
  } catch (error) {
    if (version !== allocationVersion || !editor.open) return;
    showMessage($(".form-error", entryForm), "Impossibile verificare gli arretrati. " + error.message);
    return;

  }
  if (version === allocationVersion) submit.disabled = false;
}

function parseCents(value) {
  const normalized = value.trim().replace(",", ".");
  if (!/^\d{1,6}(\.\d{1,2})?$/.test(normalized)) throw new Error("Inserisci un importo valido, ad esempio 24,50.");
  const [euros, cents = ""] = normalized.split(".");
  const amount = Number(euros) * 100 + Number(cents.padEnd(2, "0"));
  if (amount < 1) throw new Error("Inserisci un importo maggiore di zero.");
  return amount;
}

async function submitEntry(event) {
  event.preventDefault();
  const submit = $('button[type="submit"]', entryForm);
  if (submit.disabled) return;
  submit.disabled = true;
  const active = entry;
  try {
    const fields = entryForm.elements;
    const target = { id: active.item.id, month: fields.month.value,
      day: fields.day.value, cents: parseCents(fields.amount.value) };
    if (active.kind === "expense") {
      target.description = fields.description.value;
      target.people = Array.from(entryForm.querySelectorAll("input[name=share]:checked"), input => Number(input.value));
    } else {
      target.note = fields.description.value;
      target.person_id = Number(fields.person.value);
      target.arrears_target = fields.arrears_target.value === "current" ? null : fields.arrears_target.value;
    }
    if (active.item.key) target.source_key = active.item.key;
    await api(active.item.key && active.kind === "expense" ? "bank/assign" : active.kind, target);
    editor.close();
    month = target.month;
    if (await refresh()) showMessage($("#notice"), active.kind === "expense" ? "Spesa salvata." : "Versamento salvato.");
  } catch (error) {
    showMessage($(".form-error", entryForm), error.message);
  } finally {
    submit.disabled = false;
  }
}

async function removeEntry() {
  const control = $("#entry-delete");
  if (control.disabled || !window.confirm("Eliminare definitivamente questa registrazione?")) return;
  control.disabled = true;
  try {
    await api("remove", { kind: entry.kind, id: entry.item.id });
    editor.close();
    if (await refresh()) showMessage($("#notice"), "Registrazione eliminata.");
  } catch (error) {
    showMessage($(".form-error", entryForm), error.message);
  } finally {
    control.disabled = false;
  }
}

function editPerson(person) {
  personID = person?.id ?? null;
  $("#person-form").elements.person_name.value = person?.name || "";
  $("#person-save").textContent = person ? "Salva nome" : "Aggiungi";
  $("#person-reset").hidden = !person;
  showMessage($("#person-form .form-error"), "");
}

function drawPeople() {
  $("#people-list").replaceChildren(...data.people.map(person => {
    const item = element("li");
    item.append(element("strong", person.name), button("Rinomina", () => editPerson(person)));
    return item;
  }));
}

async function submitPerson(event) {
  event.preventDefault();
  const submit = $("#person-save");
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    await api("person", { id: personID, name: event.currentTarget.elements.person_name.value });
    if (await refresh()) drawPeople();
    editPerson();
  } catch (error) {
    showMessage($("#person-form .form-error"), error.message);
  } finally {
    submit.disabled = false;
  }
}

function showView(view) {
  activeView = view;
  document.querySelectorAll("[data-view]").forEach(control => {
    control.setAttribute("aria-pressed", String(control.dataset.view === view));
  });
  for (const name of ["ledger", "movements", "stats"]) $("#" + name + "-view").hidden = name !== view;
  $("#month-heading").hidden = view === "stats";
  if (view === "stats") loadStats();
}

function movementState(item) {
  if (item.imported) return "done";
  return item.pending ? "pending" : "todo";
}

function openMovementEntry(item) {
  const isExpense = item.signed_cents < 0;
  openEntry(isExpense ? "expense" : "payment", {
    key: item.key, day: item.day, cents: Math.abs(item.signed_cents),
    description: item.description, note: item.description,
  });
}

async function openLinkedEntry(item) {
  const isExpense = Boolean(item.expense_id);
  const period = isExpense ? item.expense_month : item.payment_month;
  const id = isExpense ? item.expense_id : item.payment_id;
  if (period !== month) {
    month = period;
    if (!(await refresh())) return;
    showView("ledger");
  }
  const entry = (isExpense ? data.expenses : data.payments).find(row => row.id === id);
  if (entry?.pending_cents) {showView("ledger"); $("#expenses").scrollIntoView(); return;}
  if (entry) openEntry(isExpense ? "expense" : "payment", entry);
  else showMessage($("#notice"), "La registrazione è cambiata. Ricarica il mese.");
}

function drawMovements() {
  const status = $("#movement-status").value;
  const direction = $("#movement-type").value;
  const visible = (data.movements || []).filter(item =>
    (!status || status === "all" || movementState(item) === status) &&
    (!direction || direction === "all" || (direction === "in") === (item.signed_cents > 0)));
  const income = visible.reduce((sum, row) => sum + Math.max(0, row.signed_cents), 0);
  const outflow = visible.reduce((sum, row) => sum + Math.max(0, -row.signed_cents), 0);
  const totals = element("dl");
  field(totals, "Entrate", money(income));
  field(totals, "Uscite", money(outflow));
  field(totals, "Movimenti", String(visible.length));
  $("#movement-totals").replaceChildren(totals);
  const list = $("#movement-list");
  refreshBatchButton();
  if (!visible.length) {
    const row = element("tr");
    const empty = element("td", "Nessun movimento per il mese e i filtri selezionati.", "hint");
    empty.colSpan = 5;
    row.append(empty);
    list.replaceChildren(row);
    return;
  }
  list.replaceChildren(...visible.map(item => {
    const row = element("tr");
    const selected = element("td");
    const canBatch = item.signed_cents < 0 && movementState(item) === "todo";
    if (canBatch) {
      const check = element("input");
      check.type = "checkbox";
      check.checked = selectedMovements.has(item.key);
      check.setAttribute("aria-label", "Seleziona " + item.description);
      check.onchange = () => {
        if (check.checked) selectedMovements.add(item.key);
        else selectedMovements.delete(item.key);
        refreshBatchButton();
      };
      selected.append(check);
    }
    const movement = element("td", undefined, "bank-movement");
    movement.append(element("strong", item.description), element("span", [
      dayLabel(item.day), item.category, item.fuel_status && ("Rifornimento · " + item.fuel_status),
    ].filter(Boolean).join(" · "), "hint"));
    const amount = element("td", money(item.signed_cents), "bank-amount");
    const state = movementState(item);
    const status = element("td", undefined, "movement-attribution");
    const label = { done: "Rendicontato", pending: "In attesa banca", todo: "Da rendicontare" }[state];
    status.append(element("strong", label, "movement-state state-" + state));
    if (item.shares.length) {
      status.append(element("span", item.shares.map(share =>
        personName(share.person_id) + " " + money(share.cents)).join(" · "), "hint"));
    } else if (item.possible) {
      status.append(element("span", "Possibile corrispondenza nel rendiconto", "hint"));
    }
    const actions = element("td");
    if (state === "done") {
      actions.append(button("Apri registrazione", () => openLinkedEntry(item)));
    } else if (state === "todo") {
      actions.append(button(item.signed_cents > 0 ? "Registra versamento" : "Ripartisci", () => openMovementEntry(item)));
      if (item.possible) actions.append(button("Collega esistente", () => openMatch(item)));
    }
    row.append(selected, movement, amount, status, actions);
    return row;
  }));
}

function refreshBatchButton() {
  const control = $("#movement-batch");
  const count = selectedMovements.size;
  control.disabled = count === 0;
  control.textContent = count ? "Ripartisci selezionati (" + count + ")" : "Ripartisci selezionati";
}

function openBatch() {
  const keys = Array.from(selectedMovements);
  if (!keys.length) return;
  movementAction = { keys };
  $("#movement-title").textContent = "Ripartisci " + keys.length + (keys.length === 1 ? " uscita" : " uscite");
  $("#movement-detail").textContent = "Le stesse persone saranno associate a ogni uscita.";
  $("#match-field").hidden = true;
  $("#batch-field").hidden = false;
  $("#batch-people").replaceChildren(...data.people.map(person => {
    const label = element("label", undefined, "choice");
    const check = element("input");
    Object.assign(check, { type: "checkbox", value: person.id, checked: [1, 2].includes(person.id) });
    label.append(check, document.createTextNode(person.name));
    return label;
  }));
  $('button[type="submit"]', movementForm).disabled = false;
  showMessage($(".form-error", movementForm), "");
  movementDialog.showModal();
}

async function openMatch(item) {
  if (movementDialog.open) return;
  movementAction = { key: item.key };
  $("#movement-title").textContent = "Collega registrazione esistente";
  $("#movement-detail").textContent = dayLabel(item.day) + " · " + money(item.signed_cents);
  $("#match-field").hidden = true;
  $("#batch-field").hidden = true;
  const error = $(".form-error", movementForm);
  const submit = $('button[type="submit"]', movementForm);
  submit.disabled = true;
  showMessage(error, "");
  movementDialog.showModal();
  const action = movementAction;
  try {
    const matches = await api("bank/matches?key=" + encodeURIComponent(item.key));
    if (!movementDialog.open || movementAction !== action) return;
    if (!matches.length) {
      showMessage(error, "Nessuna registrazione abbinabile con la stessa data e importo.");
      return;
    }
    movementForm.elements.match.replaceChildren(option("", "Seleziona la registrazione"), ...matches.map(row =>
      option(row.id, [row.label, row.people, monthLabel(row.month)].filter(Boolean).join(" · "))));
    $("#match-field").hidden = false;
    submit.disabled = false;
  } catch (failure) {
    if (movementDialog.open && movementAction === action) showMessage(error, failure.message);
  }
}

async function submitMovementAction(event) {
  event.preventDefault();
  if (savingMovement) return;
  const submit = $('button[type="submit"]', movementForm);
  if (submit.disabled) return;
  const error = $(".form-error", movementForm);
  const close = $(".close", movementDialog);
  savingMovement = submit.disabled = close.disabled = true;
  showMessage(error, "");
  try {
    if (movementAction.keys) {
      const people = Array.from($("#batch-people").querySelectorAll("input:checked"), check => Number(check.value));
      if (!people.length) throw new Error("Seleziona almeno una persona.");
      await api("bank/assign", { keys: movementAction.keys, people });
    } else {
      const id = Number(movementForm.elements.match.value);
      if (!id) throw new Error("Seleziona la registrazione da collegare.");
      await api("bank/link", { source_key: movementAction.key, id });
    }
    movementDialog.close();
    if (await refresh()) showMessage($("#notice"), "Attribuzione salvata.");
  } catch (failure) {
    showMessage(error, failure.message);
  } finally {
    savingMovement = submit.disabled = close.disabled = false;
  }
}

async function importBankFile(event) {
  event.preventDefault();
  if (bankSaving) return;
  const form = event.currentTarget;
  const submit = $('button[type="submit"]', form);
  const error = $(".form-error", form);
  const close = $(".close", bankDialog);
  bankSaving = submit.disabled = close.disabled = true;
  showMessage(error, "");
  try {
    const file = $("#bank-file").files[0];
    let raw = $("#bank-text").value;
    let payload;
    if (file) {
      if (file.size > 1_000_000) throw new Error("Il file supera 1 MB.");
      const bytes = new Uint8Array(await file.arrayBuffer());
      if (/\.xls$/i.test(file.name) || (bytes[0] === 0xd0 && bytes[1] === 0xcf)) {
        const chunks = [];
        for (let index = 0; index < bytes.length; index += 16384) {
          chunks.push(String.fromCharCode(...bytes.subarray(index, index + 16384)));
        }
        payload = { xls: btoa(chunks.join("")) };
      } else {
        raw = new TextDecoder().decode(bytes);
        if (raw.includes("\ufffd")) raw = new TextDecoder("windows-1252").decode(bytes);
      }
    }
    if (!payload && !raw.trim()) throw new Error("Scegli un file o incolla una tabella.");
    const result = await api("bank/archive", payload || { raw });
    if (!result.months.length) throw new Error("Nessun movimento valido nel file.");
    if (!result.months.includes(month)) month = result.months[0];
    $("#movement-status").value = $("#movement-type").value = "all";
    bankDialog.close();
    showView("movements");
    if (await refresh()) {
      const detail = [result.added + " nuovi movimenti", result.existing + " già in archivio"];
      if (result.updated) detail.push(result.updated + " aggiornati dalla banca");
      if (result.skipped) detail.push(result.skipped + " righe non riconosciute");
      showMessage($("#notice"), detail.join(" · "));
    }
  } catch (failure) {
    showMessage(error, failure.message);
  } finally {
    bankSaving = submit.disabled = close.disabled = false;
  }
}

function report(start, end, person) {
  const query = new URLSearchParams({ from: start, to: end });
  if (person) query.set("person", person);
  return api("report?" + query);
}

function personOptions(select) {
  const previous = select.value;
  select.replaceChildren(option(0, "Tutte le persone"), ...data.people.map(person => option(person.id, person.name)));
  if (Array.from(select.options).some(item => item.value === previous)) select.value = previous;
}

function setStatsYear() {
  const form = statsForm.elements;
  if (!form.year.checkValidity()) return;
  const year = String(Number(form.year.value)).padStart(4, "0");
  form.start.value = year + "-01-01";
  form.end.value = year + "-12-31";
}

async function loadStats(event) {
  if (event) event.preventDefault();
  if (!statsForm.reportValidity()) return;
  const version = ++statsVersion;
  const { start, end, person } = statsForm.elements;
  const range = [start.value, end.value];
  const account = Number(person.value);
  showMessage($("#stats-message"), "Caricamento…");
  $("#stats-totals").replaceChildren();
  $("#stats-table-wrap").hidden = true;
  try {
    const result = await report(...range, account);
    if (version !== statsVersion) return;
    const income = total(result.payments);
    const outflow = total(result.expenses);
    const totals = element("dl");
    field(totals, "Entrate · versamenti", money(income));
    field(totals, "Uscite · quote", money(outflow));
    field(totals, "Differenza", money(income - outflow), "highlight");
    $("#stats-totals").replaceChildren(totals);
    const months = new Map();
    for (const [kind, entries] of [["income", result.payments], ["outflow", result.expenses]]) {
      for (const entry of entries) {
        const period = entry.day.slice(0, 7);
        if (!months.has(period)) months.set(period, { income: 0, outflow: 0 });
        months.get(period)[kind] += entry.cents;
      }
    }
    $("#stats-table").replaceChildren(...Array.from(months).sort(([a], [b]) => a.localeCompare(b))
      .map(([period, values]) => {
        const row = element("tr");
        const heading = element("th", monthLabel(period));
        heading.scope = "row";
        row.append(heading, element("td", money(values.income)), element("td", money(values.outflow)),
          element("td", money(values.income - values.outflow)));
        return row;
      }));
    $("#stats-table-wrap").hidden = !months.size;
    const label = (account ? personName(account) + " · " : "") + range.map(dayLabel).join(" – ");
    showMessage($("#stats-message"), months.size ? label : label + " · Nessuna registrazione");
  } catch (error) {
    if (version === statsVersion) showMessage($("#stats-message"), error.message);
  }
}

function receiptLines(title, entries) {
  const group = element("section");
  group.append(element("h3", title));
  const list = element("dl");
  entries.forEach(item => field(list, item.label, money(item.cents)));
  group.append(entries.length ? list : element("p", "Nessuna registrazione.", "receipt-empty"));
  return group;
}

const printTimeFormat = new Intl.DateTimeFormat("it-IT", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Rome",
});

function receiptData() {
  const form = $("#print-form").elements;
  const person = Number(form.receipt_person.value);
  const people = person ? data.people.filter(item => item.id === person) : data.people;
  return {
    version: 1, month, period: monthLabel(month), paper: Number(form.paper.value),
    printedAt: printTimeFormat.format(new Date()), cash: false,
    people: people.map(item => {
      const { owed, received, balance } = summarize(item.id);
      const expenses = data.expenses.flatMap(expense => expense.shares.filter(share => share.person_id === item.id)
        .map(share => ({ label: dayLabel(expense.day) + " · " + expense.description, cents: share.cents })));
      const payments = data.credits.filter(payment => payment.person_id === item.id)
        .map(payment => ({ label: [
          dayLabel(payment.day), payment.note,
          payment.recorded_month !== month ? "Versato in " + monthLabel(payment.recorded_month) : "",
        ].filter(Boolean).join(" · "), cents: payment.cents }));
      const arrears = data.arrears.filter(row => row.person_id === item.id)
        .map(row => ({ label: monthLabel(row.month), cents: row.cents }));
      return { name: item.name, owed, received, balance, expenses, payments, arrears };
    }),
  };
}

async function filteredReceipt() {
  const form = $("#print-form").elements;
  if (form.print_scope.value !== "dates") return receiptData();
  const start = form.start.value;
  const end = form.end.value;
  const person = Number(form.receipt_person.value);
  const people = person ? data.people.filter(item => item.id === person) : data.people;
  const records = await report(start, end, person);
  return {
    version: 1, month: start.slice(0, 7), period: dayLabel(start) + " – " + dayLabel(end),
    paper: Number(form.paper.value), printedAt: printTimeFormat.format(new Date()), cash: true,
    people: people.map(item => {
      const expenses = records.expenses.filter(row => row.person_id === item.id).map(row => ({
        label: dayLabel(row.day) + " · " + row.description, cents: row.cents,
      }));
      const payments = records.payments.filter(row => row.person_id === item.id).map(row => ({
        label: [dayLabel(row.day), row.note].filter(Boolean).join(" · "), cents: row.cents,
      }));
      const owed = total(expenses);
      const received = total(payments);
      return { name: item.name, owed, received, balance: owed - received, expenses, payments, arrears: [] };
    }),
  };
}

function receiptTotals(item, cash) {
  const rows = [
    ["Quote spese", item.owed], [cash ? "Versamenti ricevuti" : "Versamenti imputati", item.received],
  ];
  rows.push(cash ? ["Differenza (entrate − uscite)", -item.balance]
    : [balanceLabel(item.balance), Math.abs(item.balance)]);
  if (!cash && item.arrears.length) {
    rows.push(["Da ricevere con arretrati", Math.max(item.balance, 0) + total(item.arrears)]);
  }
  return rows;
}

function printReceipt(documentData) {
  const receipt = $("#receipt");
  receipt.className = documentData.paper === 80 ? "paper-80" : "paper-58";
  receipt.replaceChildren(element("h1", "rendiCo"),
    element("p", documentData.period, "receipt-period"),
    element("p", "Preparato il " + documentData.printedAt, "receipt-time"));
  for (const item of documentData.people) {
    const personReceipt = element("article");
    const amounts = element("dl");
    const summary = receiptTotals(item, documentData.cash);
    summary.forEach(([label, cents], index) =>
      field(amounts, label, money(cents), index === summary.length - 1 ? "receipt-total" : undefined));
    personReceipt.append(element("h2", item.name),
      receiptLines("Spese · quote", item.expenses),
      receiptLines(documentData.cash ? "Incassi del periodo" : "Versamenti imputati al mese", item.payments));
    if (item.arrears.length) personReceipt.append(receiptLines("Arretrati per mese", item.arrears));
    personReceipt.append(amounts);
    receipt.append(personReceipt);
  }
  printDialog.close();
  window.print();
}

function thermalWrap(value) {
  const words = String(value).normalize("NFKD").replace(/\p{M}/gu, "")
    .replace(/€/g, " EUR").replace(/[’‘]/g, "'").replace(/[·–—−]/g, "-")
    .replace(/[^\x20-\x7e\s]/gu, "?").trim().split(/\s+/);
  const lines = [];
  let current = "";
  for (let word of words) {
    if (current && current.length + 1 + word.length > 32) {
      lines.push(current);
      current = "";
    }
    while (word.length > 32) {
      lines.push(word.slice(0, 32));
      word = word.slice(32);
    }
    current = current ? current + " " + word : word;
  }
  lines.push(current);
  return lines;
}

function thermalReceipt(documentData) {
  const receipt = [];
  const line = (text, align = "left", bold = false) => {
    for (const part of thermalWrap(text)) receipt.push({ text: part, align, bold });
    if (receipt.length > 600) throw new Error("Lo scontrino supera 600 righe. Seleziona una persona o un periodo più breve.");
  };
  const section = (title, items) => {
    line(title, "left", true);
    if (!items.length) line("Nessuna registrazione");
    for (const item of items) {
      line(item.label);
      line(money(item.cents), "right");
    }
  };
  line("rendiCo", "center", true);
  line(documentData.period, "center", true);
  line("Preparato il " + documentData.printedAt, "center");
  for (const item of documentData.people) {
    line("--------------------------------");
    line(item.name.toLocaleUpperCase("it-IT"), "center", true);
    section("SPESE", item.expenses);
    section(documentData.cash ? "INCASSI DEL PERIODO" : "VERSAMENTI IMPUTATI", item.payments);
    if (item.arrears.length) section("ARRETRATI", item.arrears);
    line("");
    const summary = receiptTotals(item, documentData.cash);
    summary.forEach(([label, cents], index) => {
      const important = index === summary.length - 1;
      line(label, "left", important);
      line(money(cents), "right", important);
    });
  }
  return { version: 1, title: "rendiCo - " + documentData.period, source: "rendiCo", receipt };
}

async function submitPrint(destination) {
  const form = $("#print-form");
  if (printing || !form.reportValidity()) return;
  printing = true;
  const controls = Array.from(form.querySelectorAll("button"));
  controls.forEach(button => { button.disabled = true; });
  showMessage($("#print-error"), "");
  try {
    const documentData = await filteredReceipt();
    if (destination === "browser") printReceipt(documentData);
    else {
      const legacy = destination === "legacy";
      const output = legacy ? documentData : thermalReceipt(documentData);
      PonteTermico.download(output, {
        rendition: legacy, name: "rendiCo-" + documentData.month,
      });
      printDialog.close();
      showMessage($("#notice"), legacy ? "Apri il file .rendiconto in ScontrinoStudio o Ponte Termico."
        : "Apri il file .stampa58 in Ponte Termico sul Mac.");
    }
  } catch (error) {
    showMessage($("#print-error"), error.message);
  } finally {
    printing = false;
    controls.forEach(button => { button.disabled = false; });
  }
}

function updatePrintScope() {
  const form = $("#print-form").elements;
  const custom = form.print_scope.value === "dates";
  $("#print-dates").hidden = !custom;
  form.start.required = form.end.required = custom;
  $("#scontrinostudio").hidden = custom;
}

$("#previous").onclick = () => moveMonth(-1);
$("#next").onclick = () => moveMonth(1);
monthInput.onchange = () => setMonth(monthInput.value);
$("#history").onchange = event => setMonth(event.currentTarget.value);
$("#new-expense").onclick = () => openEntry("expense");
$("#new-payment").onclick = () => openEntry("payment");
$("#entry-delete").onclick = removeEntry;
entryForm.onsubmit = submitEntry;
$("#people-open").onclick = () => { drawPeople(); editPerson(); peopleDialog.showModal(); };
$("#person-reset").onclick = () => editPerson();
$("#person-form").onsubmit = submitPerson;
$("#bank-open").onclick = $("#bank-upload").onclick = () => bankDialog.showModal();
bankDialog.onclose = () => {
  $("#bank-form").reset();
  showMessage($("#bank-form .form-error"), "");
};
bankDialog.oncancel = event => { if (bankSaving) event.preventDefault(); };
$("#bank-form").onsubmit = importBankFile;
$("#bank-people").onclick = $("#people-open").onclick;
$("#movement-status").onchange = $("#movement-type").onchange = () => {
  selectedMovements.clear();
  drawMovements();
};
$("#movement-batch").onclick = openBatch;
movementForm.onsubmit = submitMovementAction;
movementDialog.oncancel = event => { if (savingMovement) event.preventDefault(); };
document.querySelectorAll("[data-view]").forEach(control => {
  control.onclick = () => showView(control.dataset.view);
});
statsForm.elements.year.value = month.slice(0, 4);
setStatsYear();
statsForm.elements.year.onchange = setStatsYear;
statsForm.onsubmit = loadStats;
const entryFields = entryForm.elements;
entryFields.person.onchange = () => loadAllocationChoices("");
entryFields.month.onchange = () => { if (entry.kind === "payment") loadAllocationChoices(); };
entryFields.arrears_target.onchange = drawAllocationNote;
entryFields.amount.oninput = drawAllocationNote;
editor.onclose = () => {
  ++allocationVersion;
  $('button[type="submit"]', entryForm).disabled = false;
};
$("#print-open").onclick = () => {
  const form = $("#print-form").elements;
  personOptions(form.receipt_person);
  const [year, part] = month.split("-").map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][part - 1];
  form.start.value = month + "-01";
  form.end.value = month + "-" + days;
  form.print_scope.value = "month";
  updatePrintScope();
  showMessage($("#print-error"), "");
  printDialog.showModal();
};
$("#print-form").elements.print_scope.onchange = updatePrintScope;
$("#print-form").onsubmit = event => {
  event.preventDefault();
  submitPrint(event.submitter?.value || "browser");
};
printDialog.oncancel = event => { if (printing) event.preventDefault(); };
$("#scontrinostudio").onclick = () => submitPrint("legacy");
document.querySelectorAll("dialog .close").forEach(control => {
  control.onclick = () => control.closest("dialog").close();
});
monthInput.value = month;
$("#period").textContent = monthLabel(month);
createActions.forEach(selector => { $(selector).disabled = true; });
refresh();
