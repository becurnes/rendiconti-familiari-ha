import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "rendiconti_familiari"
sys.path.insert(0, str(SOURCE))
sandbox = tempfile.TemporaryDirectory()
os.environ["RENDICONTI_DATA"] = sandbox.name

import bootstrap
import lan_https
import server


class IngressTest(unittest.TestCase):
    def request(self, address="172.30.32.2", user="titolare", path="/api/month"):
        result = []
        reply = server.application({
            "REMOTE_ADDR": address, "HTTP_X_REMOTE_USER_NAME": user,
            "REQUEST_METHOD": "GET", "PATH_INFO": path,
            "QUERY_STRING": "month=2026-10", "wsgi.input": io.BytesIO(),
        }, lambda status, headers: result.append((status, dict(headers))))
        return *result[0], b"".join(reply)

    def test_only_supervisor_and_configured_user(self):
        server.init_db()
        with patch.object(server, "ALLOWED_USER", "titolare"):
            status, headers, body = self.request()
            self.assertEqual(status, "200 OK")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(len(json.loads(body)["people"]), 2)
            self.assertEqual(self.request(address="192.0.2.1")[0], "403 Forbidden")
            self.assertEqual(self.request(user="")[0], "403 Forbidden")
            self.assertEqual(self.request(path="/api/session")[0], "404 Not Found")

    def test_transport_body_limit(self):
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            port = candidate.getsockname()[1]
        with tempfile.TemporaryDirectory() as data, subprocess.Popen(
            [sys.executable, "-B", str(SOURCE / "server.py")],
            env={**os.environ, "RENDICONTI_DATA": data,
                 "RENDICONTI_DEMO": "1", "RENDICONTI_PORT": str(port)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                for _ in range(60):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except ConnectionRefusedError:
                        self.assertIsNone(process.poll())
                        time.sleep(0.05)
                else:
                    self.fail("Waitress non ha avviato il listener di prova.")
                client = HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    client.request("GET", "/api/month?month=2026-10")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    client.request("POST", "/api/bank",
                                   body=iter([b'{"raw":"Data;', b'Descrizione;Importo"}']),
                                   headers={"Content-Type": "application/json", "X-Rendiconti": "1"},
                                   encode_chunked=True)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    client.request("POST", "/api/bank", headers={
                        "Content-Length": str(server.MAX_REQUEST_BODY + 1),
                        "Content-Type": "application/json", "X-Rendiconti": "1",
                    })
                    self.assertEqual(client.getresponse().status, 413)
                finally:
                    client.close()
            finally:
                process.terminate()


class LanTest(unittest.TestCase):
    def test_optional_explicit_private_network(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            runtime.mkdir()
            (runtime / "previous-key").write_text("fixture")
            self.assertEqual(lan_https.prepare_gateway({}, 0, 0, Path(directory), runtime), "")
            self.assertFalse(runtime.exists())
            valid = {"lan_https": True, "lan_hostname": "rendiconti.example.test", "lan_ipv4": "192.168.1.0/24"}
            self.assertEqual(lan_https.network_settings(valid)[0], "rendiconti.example.test")
            for network in ("0.0.0.0/0", "10.0.0.0/8", "192.168.1.2/24", "192.0.2.0/24", "fd00::/64"):
                with self.subTest(network=network), self.assertRaises(ValueError):
                    lan_https.network_settings({**valid, "lan_ipv4": network})
            with self.assertRaisesRegex(ValueError, "lan-fullchain.pem"):
                lan_https.prepare_gateway(valid, 0, 0, Path(directory), runtime)

    def test_lan_rejects_old_banking_route_and_checks_post_origin(self):
        server.init_db()
        metadata = {
            "HTTP_X_RENDICONTI_ORIGIN": "https://rendiconti.example.test:8443",
            "QUERY_STRING": "month=2026-10", "CONTENT_TYPE": "application/json", "HTTP_X_RENDICONTI": "1",
        }

        def request(path, method, origin="", payload=b""):
            headers = []
            response = server.lan_application({
                **metadata, "PATH_INFO": path, "REQUEST_METHOD": method,
                "HTTP_ORIGIN": origin, "CONTENT_LENGTH": str(len(payload)), "wsgi.input": io.BytesIO(payload),
            }, lambda status, fields: headers.append((status, dict(fields))))
            return *headers[0], json.loads(b"".join(response))

        status, headers, payload = request("/api/month", "GET")
        self.assertEqual(status, "200 OK")
        self.assertNotIn("openBanking", payload)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        valid_origin = metadata["HTTP_X_RENDICONTI_ORIGIN"]
        self.assertEqual(request("/api/open-banking", "POST", valid_origin,
                                 b'{"action":"status"}')[0], "404 Not Found")
        csv_body = b'{"raw":"Data;Descrizione;Importo"}'
        self.assertEqual(request("/api/bank", "POST", "https://other.example.test", csv_body)[0], "403 Forbidden")
        self.assertEqual(request("/api/bank", "POST", valid_origin, csv_body)[0], "200 OK")


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = patch.object(server, "DB", Path(temporary.name) / "test.sqlite3")
        database.start()
        self.addCleanup(database.stop)
        server.init_db()

    def test_corrupt_excel_stays_out_of_the_ledger(self):
        invalid_workbook = base64.b64encode(bytes.fromhex("d0cf11e0a1b11ae1")).decode()
        with server.database() as db:
            with self.assertRaisesRegex(server.InputError, "danneggiato"):
                server.xls_preview(db, invalid_workbook)
            self.assertEqual(server.month_data(db, "2026-11")["expenses"], [])

    def test_excel_timeout_releases_the_reader_slot(self):
        invalid_workbook = base64.b64encode(bytes.fromhex("d0cf11e0a1b11ae1")).decode()
        with server.database() as db, patch.object(
            server.subprocess, "run", side_effect=subprocess.TimeoutExpired("xls_reader.py", 4)
        ):
            with self.assertRaisesRegex(server.InputError, "interrotta"):
                server.xls_preview(db, invalid_workbook)
        self.assertTrue(server.XLS_READER_SLOT.acquire(blocking=False))
        server.XLS_READER_SLOT.release()

    def test_preview_and_batch_import(self):
        sample = (
            "Data operazione;Descrizione;Entrate;Uscite;Stato\n"
            "10 novembre 2026;Spesa;;-2,01;Contabilizzato\n"
            "10 novembre 2026;Spesa;;-2,01;Contabilizzato\n"
            "11 novembre 2026;In arrivo;;-3,20;Da contabilizzare\n"
            "12 novembre 2026;Bonifico;30,00;-;Contabilizzato\n"
            ";Totale;;-7,22;"
        )
        with server.database() as db:
            server.save_person(db, {"name": "Persona esterna"})
            preview = server.bank_preview(db, sample)
            self.assertEqual((preview["pending"], preview["skipped"]), (1, 0))
            first, second = preview["movements"]
            self.assertNotEqual(first["key"], second["key"])
            self.assertEqual(server.month_data(db, "2026-11")["expenses"], [])
            server.import_movements(db, {"month": "2026-11", "movements": [
                {**first, "people": [3]}, {**second, "people": [1, 3]},
            ]})
            expenses = server.month_data(db, "2026-11")["expenses"]
            self.assertEqual(expenses[0]["shares"], [{"person_id": 3, "cents": 201}])
            self.assertEqual(expenses[1]["shares"], [
                {"person_id": 1, "cents": 101}, {"person_id": 3, "cents": 100},
            ])
            self.assertTrue(all(item["imported"] for item in server.bank_preview(db, sample)["movements"]))

    def test_bank_archive_deduplicates_and_tracks_links(self):
        raw = (
            "Data;Descrizione;Entrate;Uscite;Stato\n"
            "29/10/2026;Prima spesa;;3,10;Contabilizzato\n"
            "01/11/2026;Seconda spesa;;5,01;Contabilizzato\n"
            "02/11/2026;Spesa manuale;;2,00;Contabilizzato\n"
            "03/11/2026;Rimborso;5,00;;Contabilizzato\n"
            "09/11/2026;Spesa in attesa;;4,10;Da contabilizzare"
        )
        with server.database() as db:
            first = server.archive_file(db, {"raw": raw})
        self.assertEqual(first["added"], 5)
        self.assertEqual(first["months"], ["2026-11", "2026-10"])
        with server.database() as db:
            duplicate = server.archive_file(db, {"raw": raw})
        self.assertEqual((duplicate["added"], duplicate["existing"]), (0, 5))
        with server.database() as db:
            movements = {row["description"]: row for row in server.archived_movements(db, "2026-11")}
            self.assertEqual(len(movements), 4)
            expense = movements["Seconda spesa"]
            payment = movements["Rimborso"]
            pending = movements["Spesa in attesa"]
            with self.assertRaises(server.InputError):
                server.assign_movements(db, {"source_key": pending["key"], "people": [1]})
            server.assign_movements(db, {"keys": [expense["key"]], "people": [1, 2]})
            server.save_payment(db, {
                "month": "2026-11", "day": payment["day"], "person_id": 2, "cents": 500,
                "source_key": payment["key"],
            })
            manual = movements["Spesa manuale"]
            server.save_expense(db, {
                "month": "2026-11", "day": manual["day"], "description": "Già registrata",
                "cents": 200, "people": [1],
            })
            source = server.movement_source(db, manual["key"])
            existing = server.movement_matches(db, source)
            self.assertEqual(len(existing), 1)
            server.link_movement(db, {"source_key": manual["key"], "id": existing[0]["id"]})
            movements = {row["description"]: row for row in server.archived_movements(db, "2026-11")}
            self.assertEqual(movements["Seconda spesa"]["shares"], [
                {"person_id": 1, "cents": 251}, {"person_id": 2, "cents": 250},
            ])
            self.assertEqual(movements["Rimborso"]["shares"], [{"person_id": 2, "cents": 500}])
            self.assertTrue(movements["Spesa manuale"]["imported"])
            db.execute("DELETE FROM expenses WHERE source_key=?", (expense["key"],))
            archived = server.archived_movements(db, "2026-11")
            self.assertFalse(next(row for row in archived if row["key"] == expense["key"])["imported"])
        with server.database() as db:
            posted = server.archive_file(db, {"raw": raw.replace("Da contabilizzare", "Contabilizzato")})
            self.assertEqual((posted["added"], posted["updated"]), (0, 1))
            self.assertFalse(next(row for row in server.archived_movements(db, "2026-11")
                                  if row["key"] == pending["key"])["pending"])

    def test_period_report_filters_effective_dates_and_person(self):
        with server.database() as db:
            server.save_expense(db, {
                "month": "2026-10", "day": "2026-11-04", "description": "Spesa",
                "cents": 701, "people": [1, 2],
            })
            server.save_payment(db, {"month": "2026-10", "day": "2026-11-05", "person_id": 2, "cents": 200})
            report = server.period_data(db, "2026-11-04", "2026-11-05", 2)
            self.assertEqual([row["cents"] for row in report["expenses"]], [350])
            self.assertEqual([row["cents"] for row in report["payments"]], [200])
            self.assertEqual(server.period_data(db, "2026-11-05", "2026-11-05", 2)["expenses"], [])
            self.assertEqual(server.period_data(db, "2026-11-04", "2026-11-05", 1)["payments"], [])
            with self.assertRaises(server.InputError):
                server.period_data(db, "2026-11-05", "2026-11-04", 2)

    def test_payment_allocation_preserves_the_month_of_collection(self):
        with server.database() as db:
            for month, cents in (("2026-09", 1250), ("2026-10", 1000)):
                server.save_expense(db, {
                    "month": month, "day": month + "-01", "description": "Utenza",
                    "cents": cents, "people": [1],
                })
            server.save_payment(db, {
                "month": "2026-11", "day": "2026-11-20", "person_id": 1,
                "cents": 3000, "arrears_target": "all",
            })
            current = server.month_data(db, "2026-11")
            self.assertEqual(current["arrears"], [])
            self.assertEqual(current["payments"][0]["cents"], 3000)
            self.assertEqual(current["credits"][0]["cents"], 750)
            self.assertEqual(current["payments"][0]["allocations"], [
                {"month": "2026-09", "cents": 1250}, {"month": "2026-10", "cents": 1000},
            ])
            old_credit = server.month_data(db, "2026-10")["credits"][0]
            self.assertEqual((old_credit["recorded_month"], old_credit["day"]), ("2026-11", "2026-11-20"))
            db.execute("DELETE FROM payments WHERE id = ?", (current["payments"][0]["id"],))
            self.assertEqual([row["cents"] for row in server.prior_balances(db, "2026-11")], [1250, 1000])


class VolumeTest(unittest.TestCase):
    def test_preserves_existing_content_and_hardens_modes(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(os, "fchown") as chown:
            path = Path(directory)
            (path / "options.json").write_text('{"utente_autorizzato":"titolare"}')
            (path / "rendiconti.sqlite3").write_bytes(b"volume di prova")
            for name in bootstrap.LEGACY_BANK_FILES:
                (path / name).write_text("dati di prova")
            self.assertEqual(bootstrap.prepare_volume(path)["utente_autorizzato"], "titolare")
            self.assertTrue(all(not (path / name).exists() for name in bootstrap.LEGACY_BANK_FILES))
            self.assertEqual((path / "rendiconti.sqlite3").read_bytes(), b"volume di prova")
            self.assertEqual((path / "rendiconti.sqlite3").stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            self.assertEqual(chown.call_count, 2)


if __name__ == "__main__":
    unittest.main()
