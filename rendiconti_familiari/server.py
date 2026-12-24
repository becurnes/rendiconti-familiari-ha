import base64
import binascii
import csv
import hashlib
import hmac
import ipaddress
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

from waitress.server import create_server

from lan_https import start_gateway

ROOT = Path(__file__).resolve().parent
DEMO = os.environ.get("RENDICONTI_DEMO") == "1"
DATA = Path(os.environ.get("RENDICONTI_DATA", "/data"))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / "rendiconti.sqlite3"
MAX_CENTS = 99_999_999
ALLOWED_USER = os.environ.get("RENDICONTI_ALLOWED_USER", "").strip()
MAX_BANK_FILE = 1_000_000
MAX_BANK_ROWS = 2000
MAX_REQUEST_BODY = 2_500_000
LAN_HTTP_PORT = 8100
XLS_READER_SLOT = threading.BoundedSemaphore(1)


@contextmanager
def database():
    connection = sqlite3.connect(DB, timeout=12)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    with database() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS people (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE
        );
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month TEXT NOT NULL,
            day TEXT NOT NULL,
            description TEXT NOT NULL,
            source_key TEXT UNIQUE
        );
        CREATE TABLE IF NOT EXISTS shares (
            expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
            person_id INTEGER NOT NULL REFERENCES people(id),
            cents INTEGER NOT NULL CHECK(cents > 0),
            PRIMARY KEY(expense_id, person_id)
        );
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month TEXT NOT NULL,
            day TEXT NOT NULL,
            person_id INTEGER NOT NULL REFERENCES people(id),
            cents INTEGER NOT NULL CHECK(cents > 0),
            note TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS expenses_month ON expenses(month);
        CREATE INDEX IF NOT EXISTS payments_month ON payments(month);
        """)
        db.execute("""CREATE TABLE IF NOT EXISTS fuel_records (
            event TEXT PRIMARY KEY, rev INTEGER NOT NULL,
            expense INTEGER UNIQUE REFERENCES expenses(id) ON DELETE SET NULL,
            payment INTEGER UNIQUE REFERENCES payments(id) ON DELETE SET NULL)""")
        db.execute("BEGIN IMMEDIATE")
        if "pending_cents" not in {r["name"] for r in db.execute("PRAGMA table_info(fuel_records)")}:
            db.execute("ALTER TABLE fuel_records ADD COLUMN pending_cents INTEGER")
        payment_columns = {column["name"] for column in db.execute("PRAGMA table_info(payments)")}
        if "arrears_target" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN arrears_target TEXT")
        if "source_key" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN source_key TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS payments_source_key ON payments(source_key)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS bank_movements (
                source_key TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                description TEXT NOT NULL,
                signed_cents INTEGER NOT NULL CHECK(signed_cents != 0),
                category TEXT NOT NULL,
                pending INTEGER NOT NULL CHECK(pending IN (0, 1))
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS bank_movements_day ON bank_movements(day)")
        db.execute("CREATE INDEX IF NOT EXISTS expenses_day ON expenses(day)")
        db.execute("CREATE INDEX IF NOT EXISTS payments_day ON payments(day)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS payment_allocations (
                payment_id INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
                month TEXT NOT NULL,
                cents INTEGER NOT NULL CHECK(cents > 0),
                PRIMARY KEY(payment_id, month)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS payment_allocations_month ON payment_allocations(month)")
        db.execute("""
            CREATE VIEW IF NOT EXISTS payment_credits AS
            SELECT id AS payment_id, month, day, person_id, note, month AS recorded_month,
                cents - COALESCE(
                    (SELECT SUM(a.cents) FROM payment_allocations a WHERE a.payment_id = payments.id), 0
                ) AS cents
            FROM payments
            UNION ALL
            SELECT p.id, a.month, p.day, p.person_id, p.note, p.month, a.cents
            FROM payment_allocations a JOIN payments p ON p.id = a.payment_id
        """)
        db.executemany("INSERT OR IGNORE INTO people(id, name) VALUES (?, ?)",
                       [(1, "Mamma"), (2, "Papà")])


class InputError(Exception):
    pass


def valid_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise InputError("Data non valida.")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise InputError("Data non valida.") from None
    return value


def valid_month(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        raise InputError("Mese non valido.")
    valid_day(value + "-01")
    return value


def positive_int(value, maximum=2**53 - 1):
    if type(value) is not int or not 1 <= value <= maximum:
        raise InputError("Numero o importo non valido.")
    return value


def clean_text(value, maximum, required=False):
    if not isinstance(value, str) or len(value.strip()) > maximum:
        raise InputError(f"Campo di testo non valido (massimo {maximum} caratteri).")
    value = value.strip()
    if required and not value:
        raise InputError("Compila tutti i campi obbligatori.")
    return value


def rows(db, query, params=()):
    return [dict(row) for row in db.execute(query, params)]


def month_data(db, month):
    people = rows(db, "SELECT id, name FROM people ORDER BY id")
    expenses = rows(db, """
        SELECT e.id, day, description, source_key, f.pending_cents FROM expenses e LEFT JOIN fuel_records f ON f.expense=e.id
        WHERE month = ? ORDER BY day, id
    """, (month,))
    by_id = {expense["id"]: expense for expense in expenses}
    for expense in expenses:
        expense["shares"] = []
        expense["cents"] = expense["pending_cents"] or 0
    for share in rows(db, """
        SELECT expense_id, person_id, cents FROM shares JOIN expenses ON expenses.id = expense_id
        WHERE month = ? ORDER BY person_id
    """, (month,)):
        expense = by_id[share.pop("expense_id")]
        expense["shares"].append(share)
        expense["cents"] += share["cents"]
    payments = rows(db, """
        SELECT id, day, person_id, cents, note, arrears_target, source_key FROM payments
        WHERE month = ? ORDER BY day, id
    """, (month,))
    by_payment = {payment["id"]: payment for payment in payments}
    for payment in payments:
        payment["allocations"] = []
    for allocation in rows(db, """
        SELECT payment_id, a.month, a.cents FROM payment_allocations a
        JOIN payments p ON p.id = a.payment_id WHERE p.month = ? ORDER BY a.month
    """, (month,)):
        by_payment[allocation.pop("payment_id")]["allocations"].append(allocation)
    credits = rows(db, """
        SELECT payment_id, day, person_id, cents, note, recorded_month FROM payment_credits
        WHERE month = ? AND cents > 0 ORDER BY day, payment_id
    """, (month,))
    months = [row["month"] for row in db.execute("""
        SELECT month FROM expenses UNION SELECT month FROM payments
        UNION SELECT SUBSTR(day, 1, 7) FROM bank_movements ORDER BY month DESC
    """)]
    return {"people": people, "expenses": expenses, "payments": payments, "credits": credits,
            "months": months, "arrears": prior_balances(db, month),
            "movements": archived_movements(db, month)}


def archived_movements(db, month):
    movements = rows(db, """
        SELECT b.source_key AS key, b.day, b.description, b.signed_cents, b.category, b.pending,
               e.id AS expense_id, e.month AS expense_month, p.id AS payment_id, p.month AS payment_month,
               CASE WHEN f.event IS NOT NULL THEN
                 CASE WHEN f.pending_cents IS NOT NULL THEN 'Saldato · pagatore da attribuire' WHEN fp.id IS NULL THEN 'Da rimborsare' ELSE 'Saldato' END END AS fuel_status,
               p.person_id, p.cents AS payment_cents
        FROM bank_movements b
        LEFT JOIN expenses e ON e.source_key = b.source_key
        LEFT JOIN payments p ON p.source_key = b.source_key
        LEFT JOIN fuel_records f ON f.expense=e.id LEFT JOIN payments fp ON fp.id=f.payment
        WHERE b.day BETWEEN ? AND ? ORDER BY b.day DESC, b.source_key
    """, (month + "-01", month + "-31"))
    charges = {}
    for share in rows(db, """
        SELECT s.expense_id, s.person_id, s.cents
        FROM bank_movements b JOIN expenses e ON e.source_key = b.source_key
        JOIN shares s ON s.expense_id = e.id WHERE b.day BETWEEN ? AND ?
        ORDER BY s.person_id
    """, (month + "-01", month + "-31")):
        charges.setdefault(share.pop("expense_id"), []).append(share)
    for movement in movements:
        person = movement.pop("person_id")
        received = movement.pop("payment_cents")
        movement["shares"] = charges.get(movement["expense_id"], [])
        if person is not None:
            movement["shares"].append({"person_id": person, "cents": received})
    mark_imported(db, movements)
    return movements


def period_data(db, start, end, person):
    if start > end:
        raise InputError("La data finale deve essere uguale o successiva a quella iniziale.")
    if person and not db.execute("SELECT 1 FROM people WHERE id = ?", (person,)).fetchone():
        raise InputError("La persona selezionata non è disponibile.")
    expenses = rows(db, """
        SELECT e.day, e.description, s.person_id, s.cents
        FROM expenses e JOIN shares s ON s.expense_id = e.id
        WHERE e.day BETWEEN ? AND ? AND (? IS NULL OR s.person_id = ?)
        ORDER BY e.day, e.id, s.person_id
    """, (start, end, person, person))
    payments = rows(db, """
        SELECT day, note, person_id, cents FROM payments
        WHERE day BETWEEN ? AND ? AND (? IS NULL OR person_id = ?)
        ORDER BY day, id
    """, (start, end, person, person))
    return {"expenses": expenses, "payments": payments}


def prior_balances(db, month, exclude_payment=None):
    balances = rows(db, """
        SELECT person_id, month, SUM(cents) AS cents
        FROM (
            SELECT person_id, month, SUM(cents) AS cents
            FROM shares JOIN expenses ON expenses.id = expense_id
            WHERE month < ? GROUP BY person_id, month
            UNION ALL
            SELECT person_id, month, -SUM(cents) AS cents
            FROM payment_credits WHERE month < ? AND payment_id IS NOT ?
            GROUP BY person_id, month
        )
        GROUP BY person_id, month
        HAVING SUM(cents) > 0
        ORDER BY month, person_id
    """, (month, month, exclude_payment))
    return balances


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.lower()) if c.isalnum())


BANK_HEADERS = {
    "day": {"data", "datacontabile", "dataoperazione", "dataregistrazione", "datamovimento",
            "dataliquidazione", "date", "datacon"},
    "description": {"descrizione", "descrizionemovimento", "descrizioneoperazione", "movimento",
                    "causale", "descrizionecausale", "operazione", "dettaglio", "description"},
    "amount": {"importo", "importoeur", "importoeneuro", "ammontare", "amount", "importoeuro"},
    "debit": {"uscite", "uscita", "addebiti", "addebito", "dare", "debito", "importoaddebito",
              "usciteeur", "importouscita", "importouscite"},
    "category": {"categoria", "category"},
    "status": {"stato", "status"},
    "credit": {"entrate", "entrata", "accrediti", "accredito", "avere", "importoaccredito", "importoentrata"},
    "sign": {"segno", "segnomovimento", "segnoimporto", "dareaavere", "dareavere", "dsa"},
}


def bank_amount(value):
    value = re.sub(r"(?i)eur|euro|€|\s", "", value).replace("−", "-")
    if value.startswith("(") and value.endswith(")"):
        value = "-" + value[1:-1]
    elif value.endswith("-"):
        value = "-" + value[:-1]
    if "," in value and "." in value:
        thousands, decimal = (".", ",") if value.rfind(",") > value.rfind(".") else (",", ".")
        value = value.replace(thousands, "").replace(decimal, ".")
    elif re.fullmatch(r"[+-]?\d{1,3}([.,]\d{3})+", value):
        value = value.replace(".", "").replace(",", "")
    else:
        value = value.replace(",", ".")
    if not re.fullmatch(r"[+-]?\d+(\.\d{1,2})?", value):
        raise ValueError("Importo non riconosciuto")
    return int(Decimal(value) * 100)


ITALIAN_MONTHS = (
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
)


def bank_date(value):
    value = value.strip()
    italian = re.fullmatch(r"(\d{1,2})\s+([a-z]+)\s+(\d{4})", value.lower())
    if italian:
        day, month, year = italian.groups()
        return date(int(year), ITALIAN_MONTHS.index(month) + 1, int(day)).isoformat()
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    raise ValueError("Data non riconosciuta")


def movement_columns(record):
    headers = [normalized(cell) for cell in record]
    mapping = {
        field: next((i for i, cell in enumerate(headers) if cell in names), None)
        for field, names in BANK_HEADERS.items()
    }
    if (mapping["day"] is not None and mapping["description"] is not None
            and (any(mapping[name] is not None for name in ("amount", "debit", "credit")))):
        return mapping
    return None


def xls_preview(db, encoded, include_all=False):
    try:
        raw = base64.b64decode(clean_text(encoded, 1_333_336, required=True), validate=True)
    except (binascii.Error, ValueError):
        raise InputError("Il file Excel non è leggibile.") from None
    if len(raw) > MAX_BANK_FILE:
        raise InputError("Il file supera 1 MB.")
    if not raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise InputError("Seleziona un file Excel .xls esportato dalla banca.")
    if not XLS_READER_SLOT.acquire(blocking=False):
        raise InputError("È già in corso la lettura di un file Excel. Riprova tra poco.")
    try:
        process = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "xls_reader.py")],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
            timeout=4, cwd=ROOT, env={"LANG": "C.UTF-8"},
        )
    except subprocess.TimeoutExpired:
        raise InputError("Lettura Excel interrotta. Esporta un periodo più breve.") from None
    except (subprocess.CalledProcessError, OSError):
        raise InputError("Il file Excel è danneggiato, troppo complesso o non supportato.") from None
    finally:
        XLS_READER_SLOT.release()
    workbook = json.loads(process.stdout)
    if workbook.get("too_large"):
        raise InputError("Il foglio Excel è troppo grande. Esporta un periodo più breve.")
    for sheet in workbook["sheets"]:
        records = iter(sheet)
        for _, record in zip(range(35), records):
            mapping = movement_columns(record)
            if mapping:
                return collect_movements(db, records, mapping, include_all)
    raise InputError("Nel file Excel mancano le colonne di data, descrizione e importo.")


def bank_preview(db, raw, include_all=False):
    for delimiter in ("\t", ";", ","):
        records = csv.reader(io.StringIO(raw.lstrip("\ufeff")), delimiter=delimiter)
        for _, record in zip(range(35), records):
            mapping = movement_columns(record)
            if mapping:
                return collect_movements(db, records, mapping, include_all)
    raise InputError("Intestazioni non riconosciute. Usa Data, Descrizione, Importo (uscite con segno meno), oppure Data, Descrizione, Uscite.")


def collect_movements(db, records, mapping, include_all):
    movements, repeats = [], {}
    skipped = pending = 0
    for record in records:
        if not any(cell.strip() for cell in record):
            continue

        def field(name):
            index = mapping[name]
            return record[index].strip() if index is not None and index < len(record) else ""

        if not field("day") and normalized(field("description")) in {"totale", "totalemovimenti"}:
            continue
        def amount(name):
            value = field(name).strip('"').strip()
            return None if value in {"", "-", "–", "—"} else bank_amount(value)

        try:
            if mapping["debit"] is not None or mapping["credit"] is not None:
                debit, credit = amount("debit"), amount("credit")
                if debit and credit:
                    raise ValueError("Dare e avere sulla stessa riga")
                signed = -abs(debit) if debit else abs(credit or 0)
            else:
                signed = amount("amount") or 0
                sign = normalized(field("sign"))
                if sign in {"d", "dare", "debito", "uscita", "addebito"} or field("sign") == "-":
                    signed = -abs(signed)
                elif sign in {"a", "avere", "credito", "entrata", "accredito"} or field("sign") == "+":
                    signed = abs(signed)
            if not signed or (signed > 0 and not include_all):
                continue
            unposted = normalized(field("status")) in {"dacontabilizzare", "noncontabilizzato", "inattesa"}
            if unposted:
                pending += 1
                if not include_all:
                    continue
            day = bank_date(field("day"))
            description = field("description")
            if not description or len(description) > 500 or abs(signed) > MAX_CENTS:
                raise ValueError("Movimento fuori dai limiti")
        except ValueError:
            skipped += 1
            continue
        identity = json.dumps([day, " ".join(description.casefold().split()), signed])
        repeats[identity] = repeats.get(identity, 0) + 1
        key = hashlib.sha256(f"{identity}:{repeats[identity]}".encode()).hexdigest()
        movements.append({"day": day, "description": description, "cents": abs(signed),
                          "signed_cents": signed, "pending": unposted,
                          "category": field("category")[:80], "key": key})
        if len(movements) > MAX_BANK_ROWS:
            raise InputError("Il file contiene più di 2.000 movimenti. Dividilo in più periodi.")
    if not include_all:
        mark_imported(db, movements)
    return {"movements": movements, "skipped": skipped, "pending": pending}


def mark_imported(db, movements):
    if not movements:
        return
    days = [row["day"] for row in movements]
    registered = rows(db, """
        SELECT e.source_key, e.day, -COALESCE(f.pending_cents,SUM(s.cents)) AS signed_cents
        FROM expenses e LEFT JOIN fuel_records f ON f.expense=e.id LEFT JOIN shares s ON e.id = s.expense_id
        WHERE e.day BETWEEN ? AND ? OR e.source_key IS NOT NULL GROUP BY e.id
        UNION ALL
        SELECT source_key, day, cents AS signed_cents FROM payments
        WHERE day BETWEEN ? AND ? OR source_key IS NOT NULL
    """, (min(days), max(days), min(days), max(days)))
    exact = {row["source_key"] for row in registered}
    possible = {(row["day"], row["signed_cents"]) for row in registered}
    for row in movements:
        row["imported"] = row["key"] in exact
        row["possible"] = not row["imported"] and (row["day"], row["signed_cents"]) in possible


def archive_file(db, data):
    if "xls" in data:
        contents = xls_preview(db, data["xls"], include_all=True)
    else:
        contents = bank_preview(db, clean_text(data.get("raw"), MAX_BANK_FILE, required=True), include_all=True)
    db.execute("BEGIN IMMEDIATE")
    added = updated = 0
    for item in contents["movements"]:
        inserted = db.execute("""
            INSERT INTO bank_movements(source_key, day, description, signed_cents, category, pending)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source_key) DO NOTHING
        """, (item["key"], item["day"], item["description"], item["signed_cents"],
              item["category"], item["pending"])).rowcount
        added += inserted
        if not inserted and not item["pending"]:
            updated += db.execute("""
                UPDATE bank_movements SET pending=0, category=?
                WHERE source_key=? AND pending=1
            """, (item["category"], item["key"])).rowcount
    reconcile_fuel(db)
    return {"added": added, "updated": updated, "existing": len(contents["movements"]) - added - updated,
            "skipped": contents["skipped"],
            "months": sorted({item["day"][:7] for item in contents["movements"]}, reverse=True)}


def movement_source(db, key, sign=None):
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise InputError("Riferimento bancario non valido.")
    item = db.execute("SELECT * FROM bank_movements WHERE source_key = ?", (key,)).fetchone()
    if item is None or (sign is not None and sign * item["signed_cents"] <= 0):
        raise InputError("Movimento bancario non disponibile.")
    if item["pending"]:
        raise InputError("Il movimento deve essere contabilizzato prima di rendicontarlo.")
    return item


def assign_movements(db, data):
    keys = data.get("keys") if "keys" in data else [data.get("source_key")]
    if not isinstance(keys, list) or not 1 <= len(keys) <= MAX_BANK_ROWS:
        raise InputError("Seleziona le uscite da ripartire.")
    for key in keys:
        item = movement_source(db, key, -1)
        save_expense(db, {"month": item["day"][:7], "day": item["day"],
                          "description": item["description"], "cents": -item["signed_cents"],
                          "source_key": item["source_key"], "people": data.get("people")})
    return {"count": len(keys)}


def movement_matches(db, item):
    if item["signed_cents"] < 0:
        return rows(db, """
            SELECT e.id, e.month, e.description AS label, COALESCE(GROUP_CONCAT(p.name, ', '),'Pagatore da attribuire') AS people
            FROM expenses e LEFT JOIN fuel_records f ON f.expense=e.id LEFT JOIN shares s ON s.expense_id = e.id LEFT JOIN people p ON p.id = s.person_id
            WHERE e.day = ? AND e.source_key IS NULL GROUP BY e.id
            HAVING COALESCE(f.pending_cents,SUM(s.cents)) = ? ORDER BY e.month, e.id
        """, (item["day"], -item["signed_cents"]))
    return rows(db, """
        SELECT t.id, t.month, t.note AS label, p.name AS people
        FROM payments t JOIN people p ON p.id = t.person_id
        WHERE t.day = ? AND t.cents = ? AND t.source_key IS NULL ORDER BY t.month, t.id
    """, (item["day"], item["signed_cents"]))


def link_movement(db, data):
    item = movement_source(db, data.get("source_key"))
    record_id = positive_int(data.get("id"))
    if not any(row["id"] == record_id for row in movement_matches(db, item)):
        raise InputError("La registrazione non corrisponde più al movimento.")
    table = "expenses" if item["signed_cents"] < 0 else "payments"
    db.execute(f"UPDATE {table} SET source_key=? WHERE id=?",
               (item["source_key"], record_id))


def save_expense(db, data):
    month, day = valid_month(data.get("month")), valid_day(data.get("day"))
    description = clean_text(data.get("description"), 500, required=True)
    cents = positive_int(data.get("cents"), MAX_CENTS)
    people = data.get("people")
    if not isinstance(people, list) or not people or len(people) > 50:
        raise InputError("Seleziona almeno una persona.")
    people = sorted({positive_int(person) for person in people})
    if cents < len(people):
        raise InputError("L'importo è troppo basso per dividerlo tra tutte le persone.")
    key = data.get("source_key")
    if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key)):
        raise InputError("Riferimento bancario non valido.")
    expense_id = data.get("id")
    if expense_id is None:
        expense_id = db.execute(
            "INSERT INTO expenses(month, day, description, source_key) VALUES (?, ?, ?, ?)",
            (month, day, description, key)
        ).lastrowid
    else:
        result = db.execute("UPDATE expenses SET month=?, day=?, description=? WHERE id=?",
                            (month, day, description, positive_int(expense_id)))
        if result.rowcount == 0:
            raise InputError("La spesa non esiste più.")
        db.execute("DELETE FROM shares WHERE expense_id = ?", (expense_id,))
    share, remainder = divmod(cents, len(people))
    db.executemany("INSERT INTO shares VALUES (?, ?, ?)", [
        (expense_id, person, share + int(index < remainder)) for index, person in enumerate(people)
    ])


    return expense_id


def import_movements(db, data):
    month = valid_month(data.get("month"))
    movements = data.get("movements")
    if not isinstance(movements, list) or not 1 <= len(movements) <= MAX_BANK_ROWS:
        raise InputError("Seleziona almeno una spesa da importare.")
    for movement in movements:
        if not isinstance(movement, dict) or not movement.get("key"):
            raise InputError("Movimento non valido.")
        day = valid_day(movement.get("day"))
        if day[:7] != month:
            raise InputError("Le spese devono appartenere al mese selezionato.")
        save_expense(db, {
            "month": month, "day": day, "description": movement.get("description"),
            "cents": movement.get("cents"), "people": movement.get("people"),
            "source_key": movement["key"],
        })
    return {"count": len(movements)}


def allocations_for(db, payment_id, month, person_id, amount, target):
    if not target:
        return []
    if target != "all" and valid_month(target) >= month:
        raise InputError("Scegli un mese precedente a quello del versamento.")
    allocations = []
    for row in prior_balances(db, month, exclude_payment=payment_id):
        if row["person_id"] != person_id or (target != "all" and row["month"] != target):
            continue
        cents = min(amount, row["cents"])
        allocations.append((row["month"], cents))
        amount -= cents
        if not amount:
            break
    if not allocations:
        raise InputError("Non ci sono più arretrati da saldare per la destinazione scelta.")
    return allocations


def save_payment(db, data):
    month, day = valid_month(data.get("month")), valid_day(data.get("day"))
    person_id, cents = positive_int(data.get("person_id")), positive_int(data.get("cents"), MAX_CENTS)
    note = clean_text(data.get("note", ""), 500)
    target = data.get("arrears_target") or None
    payment_id = data.get("id")
    previous = None
    if payment_id is not None:
        previous = db.execute("SELECT * FROM payments WHERE id = ?", (positive_int(payment_id),)).fetchone()
        if previous is None:
            raise InputError("Il versamento non esiste più.")
        if "arrears_target" not in data:
            target = previous["arrears_target"]
    source_key = previous["source_key"] if previous is not None else data.get("source_key")
    if source_key is not None:
        movement = movement_source(db, source_key, 1)
        if day != movement["day"] or cents != movement["signed_cents"]:
            raise InputError("Data e importo devono corrispondere al movimento bancario.")
    values = (month, day, person_id, cents, note, target)
    # Editing the date or note must not reassign an already recorded settlement.
    keep_allocations = previous is not None and all(previous[key] == value for key, value in (
        ("month", month), ("person_id", person_id), ("cents", cents), ("arrears_target", target),
    ))
    allocations = [] if keep_allocations else allocations_for(db, payment_id, month, person_id, cents, target)
    if previous is None:
        payment_id = db.execute("""
            INSERT INTO payments(month, day, person_id, cents, note, arrears_target, source_key)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (*values, source_key)).lastrowid
    else:
        db.execute("""
            UPDATE payments SET month=?, day=?, person_id=?, cents=?, note=?, arrears_target=? WHERE id=?
        """, (*values, payment_id))
    if not keep_allocations:
        db.execute("DELETE FROM payment_allocations WHERE payment_id = ?", (payment_id,))
        db.executemany("INSERT INTO payment_allocations VALUES (?, ?, ?)",
                       [(payment_id, period, amount) for period, amount in allocations])


    return payment_id


def save_person(db, data):
    name = clean_text(data.get("name"), 60, required=True)
    if data.get("id") is None:
        db.execute("INSERT INTO people(name) VALUES (?)", (name,))
    elif db.execute("UPDATE people SET name=? WHERE id=?",
                    (name, positive_int(data["id"]))).rowcount == 0:
        raise InputError("La persona non esiste più.")


def route(environ):
    method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
    static = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
        "/ponte-termico.js": ("ponte-termico.js", "text/javascript; charset=utf-8"),
    }
    if method == "GET" and path in static:
        filename, mime = static[path]
        return "200 OK", mime, (ROOT / filename).read_bytes()
    if method == "GET" and path in {"/api/month", "/api/arrears"}:
        query = parse_qs(environ["QUERY_STRING"], max_num_fields=8)
        month = valid_month(query.get("month", [None])[0])
        with database() as db:
            db.execute("BEGIN")
            if path == "/api/arrears":
                payment_id = query.get("exclude", [None])[0]
                if payment_id is not None:
                    payment_id = positive_int(int(payment_id))
                return result(prior_balances(db, month, exclude_payment=payment_id))
            return result(month_data(db, month))
    if method == "GET" and path == "/api/bank/matches":
        query = parse_qs(environ["QUERY_STRING"], max_num_fields=2)
        with database() as db:
            db.execute("BEGIN")
            return result(movement_matches(db, movement_source(db, query.get("key", [None])[0])))
    if method == "GET" and path == "/api/report":
        query = parse_qs(environ["QUERY_STRING"], max_num_fields=8)
        start = valid_day(query.get("from", [None])[0])
        end = valid_day(query.get("to", [None])[0])
        person = query.get("person", [None])[0]
        with database() as db:
            db.execute("BEGIN")
            return result(period_data(db, start, end, positive_int(int(person)) if person else None))
    if method != "POST" or path not in {
        "/api/fuel/payer", "/api/expense", "/api/payment", "/api/person", "/api/remove", "/api/bank", "/api/bank/import", "/api/bank/archive", "/api/bank/assign", "/api/bank/link"
    }:
        return result({"error": "Pagina non trovata."}, "404 Not Found")
    if (environ.get("HTTP_X_RENDICONTI") != "1"
            or environ.get("CONTENT_TYPE", "").partition(";")[0] != "application/json"):
        return result({"error": "Richiesta non autorizzata."}, "403 Forbidden")
    size = int(environ.get("CONTENT_LENGTH") or 0)
    if not 0 < size <= MAX_REQUEST_BODY:
        raise InputError("Richiesta vuota o file troppo grande.")
    data = json.loads(environ["wsgi.input"].read(size))
    if not isinstance(data, dict):
        raise InputError("Richiesta non valida.")
    with database() as db:
        if path == "/api/bank":
            db.execute("BEGIN")
            if "xls" in data:
                return result(xls_preview(db, data["xls"]))
            return result(bank_preview(db, clean_text(data.get("raw"), MAX_BANK_FILE, required=True)))
        if path == "/api/bank/archive":
            return result(archive_file(db, data))
        db.execute("BEGIN IMMEDIATE")
        if path == "/api/fuel/payer":
            assign_fuel_payer(db,data)
            return result({"ok": True})
        if path == "/api/bank/assign":
            return result(assign_movements(db, data))
        if path == "/api/bank/link":
            link_movement(db, data)
            return result({"ok": True})
        if path == "/api/bank/import":
            return result(import_movements(db, data))
        if path == "/api/expense":
            save_expense(db, data)
        elif path == "/api/payment":
            save_payment(db, data)
        elif path == "/api/person":
            save_person(db, data)
        else:
            table = {"expense": "expenses", "payment": "payments"}.get(str(data.get("kind")))
            if not table:
                raise InputError("Elemento non valido.")
            db.execute(f"DELETE FROM {table} WHERE id = ?", (positive_int(data.get("id")),))
        return result({"ok": True})


def result(payload, status="200 OK"):
    return status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode()


def application(environ, start_response):
    allowed_ip = "127.0.0.1" if DEMO else "172.30.32.2"
    if environ.get("REMOTE_ADDR") != allowed_ip:
        status, mime, body = result({"error": "Accedi dal menu di Home Assistant."}, "403 Forbidden")
    elif ALLOWED_USER and not DEMO and environ.get("HTTP_X_REMOTE_USER_NAME") != ALLOWED_USER:
        status, mime, body = result({"error": "Utente Home Assistant non autorizzato."}, "403 Forbidden")
    else:
        return serve(environ, start_response)
    return send(start_response, status, mime, body)


def lan_application(environ, start_response):
    # This application is served exclusively over the gateway's private Unix socket.
    if environ["REQUEST_METHOD"] == "POST":
        expected = environ.get("HTTP_X_RENDICONTI_ORIGIN")
        if not expected or environ.get("HTTP_ORIGIN") != expected:
            return send(start_response, *result({"error": "Origine non autorizzata."}, "403 Forbidden"),
                        direct=True)
    return serve(environ, start_response, direct=True)


def http_application(network, address, credential_digest):
    host = f"{address}:{LAN_HTTP_PORT}"
    expected_origin = f"http://{host}"

    def application(environ, start_response):
        remote = environ.get("REMOTE_ADDR", "")
        try:
            client_allowed = ipaddress.IPv4Address(remote) in network
        except ValueError:
            client_allowed = False
        if not client_allowed or environ.get("HTTP_HOST") != host:
            return send(start_response, *result({"error": "Accesso LAN non autorizzato."}, "403 Forbidden"),
                        direct=True)
        scheme, _, credentials = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
        supplied = hashlib.sha256(credentials.encode("latin-1")).hexdigest()
        if scheme.lower() != "basic" or not hmac.compare_digest(supplied, credential_digest):
            return send(start_response, *result({"error": "Accedi a Rendiconti."}, "401 Unauthorized"),
                        direct=True, extra_headers=[("WWW-Authenticate", 'Basic realm="Rendiconti familiari"')])
        environ["HTTP_X_RENDICONTI_ORIGIN"] = expected_origin
        return lan_application(environ, start_response)

    return application


def serve(environ, start_response, direct=False):
    try:
        status, mime, body = route(environ)
    except (InputError, csv.Error) as error:
        status, mime, body = result({"error": str(error)}, "400 Bad Request")
    except (ValueError, UnicodeError, RecursionError):
        status, mime, body = result({"error": "Formato della richiesta non valido."}, "400 Bad Request")
    except sqlite3.IntegrityError as error:
        message = {
            "UNIQUE constraint failed: expenses.source_key": "Questo movimento è già registrato.",
            "UNIQUE constraint failed: payments.source_key": "Questo movimento è già registrato.",
            "UNIQUE constraint failed: people.name": "Esiste già una persona con questo nome.",
            "FOREIGN KEY constraint failed": "La persona selezionata non è disponibile.",
        }.get(str(error), "Impossibile salvare. Controlla i valori inseriti.")
        status, mime, body = result({"error": message}, "409 Conflict")
    return send(start_response, status, mime, body, direct=direct)


def send(start_response, status, mime, body, direct=False, extra_headers=()):
    frame_ancestors = "'none'" if direct else "'self'"
    start_response(status, [
        *extra_headers,
        ("Content-Type", mime), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy", f"default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors {frame_ancestors}; form-action 'self'"),
    ])
    return [body]



def reconcile_fuel(db):
    # Reuse the same rule as the manual match. Both directions must be unique.
    for item in rows(db, """
        SELECT b.* FROM bank_movements b
        WHERE b.pending=0 AND b.signed_cents<0
          AND NOT EXISTS(SELECT 1 FROM expenses e WHERE e.source_key=b.source_key)
          AND EXISTS(SELECT 1 FROM fuel_records f JOIN expenses e ON e.id=f.expense
                     WHERE e.source_key IS NULL AND e.day=b.day)
          AND 1=(SELECT COUNT(*) FROM bank_movements other WHERE other.pending=0
                 AND other.day=b.day AND other.signed_cents=b.signed_cents)
    """):
        matches = movement_matches(db, item)
        if len(matches)==1 and db.execute("SELECT 1 FROM fuel_records WHERE expense=?", (matches[0]["id"],)).fetchone():
            db.execute("UPDATE expenses SET source_key=? WHERE id=?", (item["source_key"], matches[0]["id"]))


def record_fuel(db, data):
    key = clean_text(data["event"], 64, required=True)
    deleted = data.get("deleted", False)
    if (not re.fullmatch(r"[a-f0-9]{64}", key) or type(deleted) is not bool
            or (not deleted and type(data.get("paid")) is not bool)):
        raise InputError("Dati del rifornimento non validi.")
    revision = positive_int(data["revision"])
    old = db.execute("SELECT * FROM fuel_records WHERE event=?", (key,)).fetchone()
    if old and revision <= old["rev"]:
        return
    if deleted:
        if old:
            db.execute("DELETE FROM payments WHERE id=?", (old["payment"],))
            db.execute("DELETE FROM expenses WHERE id=?", (old["expense"],))
        # Preserve the last revision when delivery is retried or arrives out of order.
        db.execute("""INSERT OR REPLACE INTO fuel_records(event,rev,expense,payment,pending_cents)
                      VALUES(?,?,NULL,NULL,NULL)""", (key, revision))
        return
    payer = None
    if old and old["payment"] and data["paid"]:
        payer = db.execute("SELECT person_id FROM payments WHERE id=?", (old["payment"],)).fetchone()[0]
    elif data.get("person"):  # Queued items sent by Autorimessa 1.1.
        legacy = db.execute("SELECT id FROM people WHERE name=? COLLATE NOCASE",
                            (clean_text(data["person"], 60, True),)).fetchone()
        if not legacy:
            raise InputError("Persona assente in rendiCo.")
        payer = legacy["id"]
    day = valid_day(data["day"])
    amount = positive_int(data["cents"], MAX_CENTS)
    values = dict(day=day, month=day[:7], cents=amount)
    description = "Rifornimento · " + clean_text(data["description"], 220, True)
    expense = old["expense"] if old else None
    if expense:
        linked = db.execute("SELECT b.day,b.signed_cents FROM bank_movements b JOIN expenses e ON e.source_key=b.source_key WHERE e.id=?", (expense,)).fetchone()
        if linked and (linked["day"]!=day or linked["signed_cents"]!=-amount):
            raise InputError("Importo o data diversi dal movimento bancario già collegato.")
    pending = amount if data["paid"] and not payer else None
    if pending:
        if expense:
            db.execute("UPDATE expenses SET month=?,day=?,description=? WHERE id=?",
                       (day[:7],day,description,expense))
            db.execute("DELETE FROM shares WHERE expense_id=?", (expense,))
        else:
            expense=db.execute("INSERT INTO expenses(month,day,description) VALUES(?,?,?)",
                               (day[:7],day,description)).lastrowid
    else:
        people = [payer] if payer else [1,2][:amount]
        expense = save_expense(db, dict(values, id=expense, description=description, people=people))
    payment = old["payment"] if old else None
    if data["paid"] and payer:
        payment = save_payment(db, dict(values, id=payment, person_id=payer, note="Rimborso · "+description))
    elif payment:
        linked = db.execute("SELECT source_key FROM payments WHERE id=?", (payment,)).fetchone()
        if linked and linked["source_key"]:
            raise InputError("Il rimborso è già collegato a un movimento bancario.")
        db.execute("DELETE FROM payments WHERE id=?", (payment,))
        payment = None
    db.execute("INSERT OR REPLACE INTO fuel_records(event,rev,expense,payment,pending_cents) VALUES(?,?,?,?,?)", (key, revision, expense, payment,pending))
    reconcile_fuel(db)


def assign_fuel_payer(db,data):
    expense = positive_int(data.get("id"))
    payer = positive_int(data.get("person_id"))
    row = db.execute("""SELECT f.pending_cents,e.month,e.day,e.description
                        FROM fuel_records f JOIN expenses e ON e.id=f.expense
                        WHERE e.id=? AND f.pending_cents IS NOT NULL""",(expense,)).fetchone()
    if not row or not db.execute("SELECT 1 FROM people WHERE id=?", (payer,)).fetchone():
        raise InputError("Attribuzione non disponibile. Ricarica il mese.")
    values=dict(day=row["day"],month=row["month"],cents=row["pending_cents"])
    save_expense(db,dict(values,id=expense,description=row["description"],people=[payer]))
    payment=save_payment(db,dict(values,person_id=payer,note="Rimborso · "+row["description"]))
    db.execute("UPDATE fuel_records SET payment=?,pending_cents=NULL WHERE expense=?",(payment,expense))


def fuel_endpoint(env, start):
    secret = os.environ.get("FUEL_KEY", "")
    try:
        size = int(env.get("CONTENT_LENGTH") or 0)
        if env["REQUEST_METHOD"]!="POST" or env["PATH_INFO"]!="/fuel" or not 0<size<=4096:
            raise InputError("Richiesta non valida.")
        body = env["wsgi.input"].read(size)
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if len(secret)<32 or not hmac.compare_digest(signature, env.get("HTTP_X_FUEL_SIGNATURE","")):
            return send(start,*result({}, "403 Forbidden"))
        data = json.loads(body)
        if ALLOWED_USER and data.get("user") != ALLOWED_USER:
            return send(start,*result({"error":"Utente non autorizzato in rendiCo."}, "403 Forbidden"))
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            record_fuel(db, data)
        return send(start,*result({"ok":True}))
    except (InputError, TypeError, KeyError, ValueError) as error:
        return send(start,*result({"error":str(error)}, "400 Bad Request"))


def main():
    init_db()
    import mobile_tls
    mobile_tls.start(sys.modules[__name__])
    bind = "127.0.0.1" if DEMO else "0.0.0.0"
    port = int(os.environ.get("RENDICONTI_PORT", "8099")) if DEMO else 8099
    socket_map = {}
    limits = {
        "channel_timeout": 20, "cleanup_interval": 5, "max_request_header_size": 16_384,
        "max_request_body_size": MAX_REQUEST_BODY, "expose_tracebacks": False,
        "clear_untrusted_proxy_headers": True,
    }
    ingress = create_server(application, map=socket_map, listen=f"{bind}:{port}",
                            threads=6, connection_limit=64, **limits)
    if len(os.environ.get("FUEL_KEY", "")) >= 32:
        create_server(fuel_endpoint, map=socket_map, listen=("127.0.0.1:8101" if os.environ.get("FUEL_TLS_ONLY") else "0.0.0.0:8101"), threads=2,
                      connection_limit=12, max_request_body_size=4096, expose_tracebacks=False)
    http_address = os.environ.get("RENDICONTI_HTTP_ADDRESS")
    if http_address and not DEMO:
        try:
            create_server(
                http_application(ipaddress.IPv4Network(os.environ["RENDICONTI_HTTP_NETWORK"]),
                                 http_address, os.environ["RENDICONTI_HTTP_CREDENTIAL_DIGEST"]),
                map=socket_map, listen=f"0.0.0.0:{LAN_HTTP_PORT}", threads=4,
                connection_limit=32, **limits,
            )
        except (KeyError, ValueError, OSError) as error:
            print(f"Accesso HTTP LAN disattivato: {error}", file=sys.stderr)
    gateway = None
    runtime = os.environ.get("RENDICONTI_HTTPS_RUNTIME")
    if runtime and not DEMO:
        try:
            gateway = start_gateway(runtime)
            create_server(
                lan_application, map=socket_map, unix_socket=runtime + "/backend.sock",
                unix_socket_perms="600", threads=4, connection_limit=64, **limits,
            )
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            if gateway is not None:
                gateway.terminate()
                gateway.wait(timeout=5)
                gateway = None
            print(f"Accesso HTTPS LAN disattivato: {error}", file=sys.stderr)
    try:
        ingress.run()
    finally:
        if gateway is not None and gateway.poll() is None:
            gateway.terminate()
            gateway.wait(timeout=5)


if __name__ == "__main__":
    main()
