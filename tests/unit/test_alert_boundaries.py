"""Offline checks for the new email/evidence boundary; no real SMTP."""

import copy
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import smtplib
import sqlite3
import unittest
import tempfile
from pyfinder.services.alert import (
    AlertSettings,
    deliver_message,
    load_alert_settings,
    render_message,
)
from pyfinder.services.alert_delivery import AlertService
from pyfinder.services.alert_evidence import EvidenceStore, before_collection


class AlertHTML(HTMLParser):
    """Read visible rows and inline text styles without pinning the HTML markup."""

    def __init__(self, message):
        super().__init__()
        self.styles = [{}]
        self.runs = []
        self.parts = []
        self.feed(message.get_body(("html",)).get_content())
        self.close()
        self.text = "\n".join(
            " ".join(line.split()) for line in "".join(self.parts).splitlines() if line.strip()
        )

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "hr"):
            self.parts.append("\n")
            return
        heading = tag in ("h1", "h2", "h3", "h4", "h5", "h6")
        style = self.styles[-1].copy()
        if heading or tag in ("b", "strong"):
            style["font-weight"] = "bold"
        if heading:
            style.pop("font-size", None)
        for declaration in dict(attrs).get("style", "").lower().split(";"):
            name, _, value = declaration.partition(":")
            if name.strip() in ("font-size", "font-weight"):
                style[name.strip()] = value.strip()
        self.styles.append(style)
        if heading or tag in ("tr", "p", "div"):
            self.parts.append("\n")
        if tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag not in ("br", "hr"):
            self.styles.pop()

    def handle_data(self, text):
        if text.strip():
            self.runs.append((text.strip(), self.styles[-1]))
            self.parts.append(text.replace("\n", " "))


def bodies(message):
    return message.get_body(("plain",)).get_content(), AlertHTML(message).text


def single_attempt_attachments(message):
    """Match original filenames without collapsing duplicate MIME parts."""
    files = {}
    for part in message.iter_attachments():
        name = re.sub(r"^attempt-\d+-", "", part.get_filename())
        if name in files:
            raise AssertionError(f"Duplicate attachment: {name}")
        files[name] = part.get_payload(decode=True)
    return files


def settings(required=()):
    return AlertSettings(
        "configured.invalid",
        2525,
        "sender@example.invalid",
        [
            {
                "name": "ops",
                "recipients": ["recipient@example.invalid"],
                "outcomes": ["SUCCESS", "FAILED"],
                "required_attachments": list(required),
            }
        ],
    )


class SMTP:
    behavior = "success"
    calls = []
    messages = []
    envelopes = []

    def __init__(self, host, port, **options):
        self.calls.append((host, port, options))

    def starttls(self, **kwargs):
        pass

    def login(self, *args):
        pass

    def close(self):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.calls.append("send")
        self.messages.append(msg)
        self.envelopes.append((from_addr, tuple(to_addrs or ())))
        if self.behavior == "timeout":
            raise TimeoutError("private response")
        if self.behavior == "reject":
            raise smtplib.SMTPDataError(554, b"private response")
        if self.behavior == "partial":
            return {"private-recipient": (550, b"private response")}
        return {}


def reset_smtp():
    SMTP.calls = []
    SMTP.messages = []
    SMTP.envelopes = []
    SMTP.behavior = "success"


def record(tmp_path, sequence=1, status="SUCCESS"):
    service = tmp_path / "native"
    event = service / ".service/events/event"
    (event / "logs").mkdir(parents=True, exist_ok=True)
    identity = {"event_id": "event", "internal_sequence": sequence}
    (event / "status.json").write_text(json.dumps(identity))
    (event / "provenance.json").write_text(json.dumps(identity))
    (event / "product-manifest.json").write_text(json.dumps(identity))
    (event / "logs/service.log").write_text("native log")
    row = {
        "attempt_id": f"attempt-{sequence}",
        "internal_sequence": sequence,
        "request": {"event_id": "event", "configuration": "global"},
        "observation": {"details": {"internal_sequence": sequence, "status": status}},
    }
    return (service, event, row)


class AlertBoundaryTests(unittest.TestCase):
    """Exercise immutable evidence and delivery outcomes without network I/O."""

    def setUp(self):
        reset_smtp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def _assert_transport_classification(self, behavior, state):
        SMTP.behavior = behavior
        recipients = ("receiver@example.invalid", "backup@example.invalid")
        result = deliver_message(
            settings(),
            recipients,
            render_message(settings(), {}, {}),
            smtp_factory=SMTP,
        )
        self.assertEqual(result["state"], state)
        self.assertEqual(SMTP.calls[0][:2], ("configured.invalid", 2525))
        self.assertEqual(SMTP.calls[0][2]["timeout"], 30)
        # Delivery uses the SMTP envelope. The visible To header hides recipients.
        self.assertEqual(len(SMTP.envelopes), 1)
        sender, delivered_to = SMTP.envelopes[0]
        self.assertEqual(sender, "sender@example.invalid")
        self.assertCountEqual(delivered_to, recipients)
        self.assertNotIn("private", json.dumps(result))

    def test_render_is_utc_escaped_and_pure(self):
        diagnostic = {
            "event_id": "id",
            "status": "SUCCESS",
            "origin_time_epoch": 0,
            "reason": "<danger>",
        }
        previous = copy.deepcopy(diagnostic)
        message = render_message(settings(), diagnostic, {"data_0": b"exact bytes"})
        self.assertEqual(diagnostic, previous)
        self.assertIn(
            "1970-01-01 00:00:00",
            message.get_body(preferencelist=("plain",)).get_content(),
        )
        self.assertIn(
            "&lt;danger&gt;", message.get_body(preferencelist=("html",)).get_content()
        )
        self.assertTrue("Bcc" not in message and "recipient" not in message["To"])
        self.assertEqual(
            next(message.iter_attachments()).get_payload(decode=True), b"exact bytes"
        )

    def test_disabled_and_invalid_configuration(self):
        self.assertIs(load_alert_settings(), None)
        path = self.root / "secret.json"
        path.write_text('{"password":"must-not-leak"}')
        with self.assertRaises(ValueError) as error:
            load_alert_settings(path)
        self.assertNotIn("must-not-leak", str(error.exception))

    def test_finder_evidence_is_immutable(self):
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        original = self.root / "data_0"
        original.write_bytes(b"first exact invocation")
        one = store.capture_finder("private-attempt-1", {"data_0": original})
        original.write_bytes(b"next deliberate same ID")
        two = store.capture_finder("private-attempt-2", {"data_0": original})
        self.assertEqual(
            (Path(one["directory"]) / "data_0").read_bytes(), b"first exact invocation"
        )
        self.assertEqual(
            (Path(two["directory"]) / "data_0").read_bytes(), b"next deliberate same ID"
        )
        self.assertEqual(
            store.capture_finder("private-attempt-1", {"data_0": original}), one
        )

    def test_native_evidence_survives_replacement(self):
        service, event, row = record(self.root)
        store = EvidenceStore(self.root / "evidence", service)
        one = store.capture_shakemap(row)
        (event / "logs/service.log").write_text("replacement log")
        (event / "status.json").write_text(
            json.dumps({"event_id": "event", "internal_sequence": 2})
        )
        self.assertEqual(store.capture_shakemap(row), one)
        self.assertEqual(
            (Path(one["directory"]) / "service.log").read_text(), "native log"
        )
        self.assertEqual(
            one["metadata"]["unavailable"],
            [
                "shake.log",
                "intensity.jpg",
                "event.xml",
                "event_dat.xml",
                "rupture.json",
            ],
        )

    def test_wrong_sequence_blocks_capture(self):
        service, event, row = record(self.root)
        (event / "status.json").write_text(
            json.dumps({"event_id": "event", "internal_sequence": 2})
        )
        with self.assertRaises(ValueError):
            EvidenceStore(self.root / "evidence", service).capture_shakemap(row)

    def test_durable_send_deduplicates_poll_and_restart(self):
        db = self.root / "workflow.sqlite"
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        alert = AlertService(db, store, settings(), smtp_factory=SMTP)
        diagnostic = {"event_id": "same-id", "status": "FAILED"}
        alert.enqueue("one", diagnostic)
        alert.enqueue("one", diagnostic)
        alert.drain_pending()
        alert.drain_pending()
        alert.close()
        restarted = AlertService(db, store, settings(), smtp_factory=SMTP)
        restarted.drain_pending()
        restarted.enqueue("two", diagnostic)
        restarted.drain_pending()
        self.assertEqual(
            SMTP.envelopes,
            [("sender@example.invalid", ("recipient@example.invalid",))] * 2,
        )
        restarted.close()

    def test_delivery_reads_free_space_on_the_runtime_volume_for_each_email(self):
        from unittest.mock import patch

        state = self.root / "runtime" / "pyfinder" / "state"
        store = EvidenceStore(state / "alert-evidence", self.root / "native")
        alert = AlertService(state / "workflow.sqlite", store, settings(), smtp_factory=SMTP)
        self.addCleanup(alert.close)
        with patch("pyfinder.services.alert_delivery.shutil.disk_usage") as usage:
            context = {"service_summary": {"ESM_ShakeMap": {"status": "success", "normalized_count": 2}}}
            alert.enqueue("first", {"status": "SUCCESS", "event_context": context})
            # No unknown services in this message, so N/A can only refer to disk space.
            alert.enqueue("second", {"status": "FAILED", "event_context": before_collection({})})
            usage.assert_not_called()
            usage.return_value.free = 3 * 1024**3 // 2
            usage.side_effect = [usage.return_value, OSError("disk unavailable")]
            alert.drain_pending()
            self.assertEqual([call.args[0] for call in usage.call_args_list], [state, state])

        self.assertEqual(alert.delivery_states(), ["SENT", "SENT"])
        for message, expected in zip(SMTP.messages, ("1.5 GiB", "N/A"), strict=True):
            plain, html = bodies(message)
            for text, separator in ((plain, "\n\n"), (html, "\n")):
                body, note = text.split("\nNote\n")
                self.assertIn("Service summary", body)
                explanation, contact = note.strip().split(separator)
                self.assertNotIn("\n", explanation)
                self.assertIn(expected, explanation)
                if expected != "N/A":
                    self.assertIn("N/A", explanation)
                self.assertIn("EEW", contact)
                self.assertNotIn(str(state), text)

    def test_ambiguous_is_not_replayed(self):
        db = self.root / "workflow.sqlite"
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        SMTP.behavior = "timeout"
        alert = AlertService(db, store, settings(), smtp_factory=SMTP)
        alert.enqueue("one", {"event_id": "event", "status": "FAILED"})
        alert.drain_pending()
        self.assertFalse(alert.retry_failed("one", "ops"))
        alert.close()
        restarted = AlertService(db, store, settings(), smtp_factory=SMTP)
        restarted.drain_pending()
        self.assertEqual(SMTP.calls.count("send"), 1)
        restarted.close()

    def test_definite_rejection_can_be_explicitly_requeued(self):
        db = self.root / "workflow.sqlite"
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        SMTP.behavior = "reject"
        alert = AlertService(db, store, settings(), smtp_factory=SMTP)
        alert.enqueue("one", {"status": "FAILED"})
        alert.drain_pending()
        self.assertTrue(alert.retry_failed("one", "ops"))
        SMTP.behavior = "success"
        alert.drain_pending()
        self.assertEqual(SMTP.calls.count("send"), 2)
        alert.close()

    def test_required_absent_blocks_without_smtp(self):
        db = self.root / "workflow.sqlite"
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        alert = AlertService(db, store, settings(["data_0"]), smtp_factory=SMTP)
        alert.enqueue("one", {"status": "FAILED"})
        alert.drain_pending()
        with sqlite3.connect(db) as con:
            self.assertEqual(
                con.execute("SELECT state FROM alert_deliveries").fetchone()[0],
                "BLOCKED",
            )
        self.assertEqual(SMTP.calls, [])
        alert.close()

    def test_delivery_separates_original_finder_outputs_from_server_evidence(self):
        service, event, row = record(self.root)
        row["observation"]["details"]["provenance"] = {"private": "server paths"}
        (event / "logs/shake.log").write_text("private log")
        (event / "request").mkdir()
        for filename in ("event.xml", "event_dat.xml", "rupture.json"):
            (event / "request" / filename).write_bytes(b"ShakeMap input")
        products = service / "products/event/current/products"
        products.mkdir(parents=True)
        (products / "intensity.jpg").write_bytes(b"map")
        files = {"core_info_0": b"origin", "finder_rupture_list_0": b"polygon",
                 "finder-data_0": b"processed"}
        alert = AlertService(
            self.root / "workflow.sqlite", EvidenceStore(self.root / "evidence", service),
            settings([*files, "calculation-report.json", "intensity.jpg"]), smtp_factory=SMTP,
        )
        self.addCleanup(alert.close)
        alert.capture_finder("one", {"data_0": b"input"})
        alert.capture_finder("one", files)
        retained = alert.capture(row, {"status": "SUCCESS"}, execution_id="one", final=True)
        excluded = {"provenance.json", "observation.json", "service.log", "shake.log",
                    "event.xml", "event_dat.xml", "rupture.json", "product-manifest.json"}
        self.assertTrue(excluded.issubset(retained["files"]))
        alert.drain_pending()
        self.assertEqual(alert.delivery_states(), ["SENT"])
        for text in bodies(SMTP.messages[0]):
            finder = text.split("FinDer solution")[1].split("Authoritative earthquake parameters")[0]
            self.assertIn("finder_rupture_list_0", finder)
        sent = single_attempt_attachments(SMTP.messages[0])
        report = json.loads(sent.pop("calculation-report.json"))
        self.assertEqual(report["status"], "SUCCESS")
        self.assertNotIn("server paths", json.dumps(report))
        self.assertEqual(sent, {**files, "data_0": b"input", "intensity.jpg": b"map"})

    def test_server_only_requirement_blocks_even_when_file_exists(self):
        service, _, row = record(self.root)
        alert = AlertService(
            self.root / "workflow.sqlite", EvidenceStore(self.root / "evidence", service),
            settings(["provenance.json"]), smtp_factory=SMTP,
        )
        self.addCleanup(alert.close)
        alert.capture(row, {"status": "SUCCESS"}, execution_id="one", final=True)
        alert.drain_pending()
        self.assertEqual(alert.delivery_states(), ["BLOCKED"])
        self.assertEqual(SMTP.calls, [])

    def test_capture_does_not_send_and_retains_both_native_attempts(self):
        db = self.root / "workflow.sqlite"
        service, event, row = record(self.root, status="FAILED")
        alert = AlertService(
            db,
            EvidenceStore(self.root / "evidence", service),
            settings(),
            smtp_factory=SMTP,
        )
        alert.capture(
            row,
            {"status": "FAILED", "selected_configuration": "region"},
            execution_id="chain",
            final=False,
        )
        _, _, second = record(self.root, sequence=2, status="SUCCESS")
        alert.capture(
            second,
            {
                "status": "SUCCESS",
                "selected_configuration": "global",
                "requested_configuration": "region",
            },
            execution_id="chain",
            final=True,
        )
        self.assertEqual(SMTP.calls, [])
        with sqlite3.connect(db) as con:
            payload = json.loads(
                con.execute("SELECT payload FROM alert_deliveries").fetchone()[0]
            )
        self.assertEqual(
            [item["status"] for item in payload["diagnostic"]["attempts"]],
            ["FAILED", "SUCCESS"],
        )
        alert.drain_pending()
        self.assertEqual(SMTP.calls.count("send"), 1)
        alert.close()

    def test_interrupted_sending_becomes_unknown(self):
        db = self.root / "workflow.sqlite"
        store = EvidenceStore(self.root / "evidence", self.root / "native")
        alert = AlertService(db, store, settings(), smtp_factory=SMTP)
        alert.enqueue("one", {"status": "FAILED"})
        alert.close()
        with sqlite3.connect(db) as con:
            con.execute("UPDATE alert_deliveries SET state='SENDING'")
        restarted = AlertService(db, store, settings(), smtp_factory=SMTP)
        restarted.drain_pending()
        with sqlite3.connect(db) as con:
            self.assertEqual(
                con.execute("SELECT state FROM alert_deliveries").fetchone()[0],
                "UNKNOWN",
            )
        self.assertEqual(SMTP.calls, [])
        restarted.close()

    def test_transport_success(self):
        self._assert_transport_classification("success", "SENT")

    def test_transport_reject(self):
        self._assert_transport_classification("reject", "FAILED")

    def test_transport_partial(self):
        self._assert_transport_classification("partial", "PARTIAL")

    def test_transport_timeout(self):
        self._assert_transport_classification("timeout", "UNKNOWN")


class AlertConfigurationAndRecoveryTests(unittest.TestCase):
    """Exercise only temporary configuration and fake transport, never live secrets."""

    def setUp(self):
        reset_smtp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.store = EvidenceStore(self.root / "evidence", self.root / "native")
        self.db = self.root / "alerts.sqlite"

    def test_provider_subject_overrides_legacy_setting_and_finder_magnitude(self):
        path = self.root / "legacy.json"
        path.write_text(
            json.dumps(
                {
                    "smtp_server": "actual-configured.invalid",
                    "smtp_port": 587,
                    "from": "sender@example.invalid",
                    "to": ["recipient@example.invalid"],
                    "address": "historically-unused@example.invalid",
                    "password": "fake-only",
                    "subject": "Existing configured subject",
                }
            )
        )
        configured = load_alert_settings(path)
        self.assertEqual(configured.host, "actual-configured.invalid")
        self.assertEqual(
            configured.lists[0]["recipients"], ["recipient@example.invalid"]
        )
        self.assertEqual(configured.username, configured.sender)
        report = {
            "event_id": "20260816_0000360_t00005", "status": "SUCCESS",
            "event_context": {"event_id": "20260816_0000360", "magnitude": 5.5,
                              "region": "FLORES REGION, INDONESIA"},
            "finder_solution": {"magnitude": 5.9}, "selected_configuration": "italy",
        }
        message = render_message(configured, report, {})
        self.assertEqual(message["Subject"], "pyFinder 20260816_0000360 M5.5 FLORES REGION, INDONESIA")
        for text in bodies(message):
            header = text.split("FinDer solution", 1)[0]
            self.assertIn(report["event_id"], header)
            self.assertIn(report["status"], header)
        # Missing provider fields must never be filled from FinDer or a map profile.
        report["event_context"] = {}
        subject = render_message(configured, report, {})["Subject"]
        self.assertTrue(subject.startswith("pyFinder 20260816_0000360 "))
        self.assertNotIn("5.9", subject)
        self.assertNotIn("italy", subject.casefold())
        self.assertNotIn("fake-only", repr(configured))
        self.assertNotIn("recipient@example.invalid", repr(configured))

    def test_explicit_disable_never_discovers_private_files(self):
        from unittest import mock
        from pyfinder.services.alert import configured_alert_settings

        with (
            mock.patch("pathlib.Path.exists") as exists,
            mock.patch("pathlib.Path.read_text") as read,
        ):
            self.assertIsNone(
                configured_alert_settings(environment={"PYFINDER_ALERT_CONFIG": ""})
            )
        exists.assert_not_called()
        read.assert_not_called()

    def test_legacy_discovery_order_without_reading_credentials(self):
        from unittest import mock
        from pyfinder.services.alert import configured_alert_settings

        # Relocate discovery so that even a real local credentials file stays private.
        package = self.root / "pyfinder"
        services = package / "services"
        services.mkdir(parents=True)
        filename = ".pyfinder_alert_config.json"
        with mock.patch("pyfinder.services.alert.__file__", str(services / "alert.py")):
            self.assertIsNone(configured_alert_settings(environment={}))
            # The package file is the fallback. A file beside alert.py takes priority.
            for directory in (package, services):
                host = f"{directory.name}.invalid"
                (directory / filename).write_text(json.dumps({
                    "host": host, "port": 2525, "sender": "sender@example.invalid",
                    "lists": settings().lists,
                }))
                self.assertEqual(configured_alert_settings(environment={}).host, host)

    def test_uncertain_capture_is_incomplete_and_not_native_failed(self):
        service = AlertService(self.db, self.store, settings(), smtp_factory=SMTP)
        self.addCleanup(service.close)
        uncertain = {
            "attempt_id": "private",
            "internal_sequence": None,
            "submission_state": "UNCERTAIN",
            "request": {"event_id": "event"},
            "observation": None,
        }
        bundle = service.capture(
            uncertain,
            {"status": "FAILED", "final_outcome": "UNKNOWN"},
            execution_id="execution",
            final=True,
        )
        self.assertEqual(bundle["metadata"]["kind"], "incomplete-observation")
        self.assertFalse((self.root / "native").exists())
        service.drain_pending()
        self.assertEqual(SMTP.calls, [])
        message = render_message(
            settings(), {"status": "FAILED", "final_outcome": "UNKNOWN"}, {}
        )
        self.assertIn("UNKNOWN", message.get_body(("plain",)).get_content())
        self.assertNotIn("UNKNOWN", message["Subject"])

    def test_queued_legacy_alert_has_one_header_and_no_delay_suffix(self):
        report = {"event_id": "20230206_0000008_t00000", "event_context": {
            "magnitude": 0.0, "region": "Example\r\nBcc: other@example.invalid",
        }}
        message = render_message(settings(), report, {})
        self.assertEqual(message["Subject"], "pyFinder 20230206_0000008 M0.0 Example Bcc: other@example.invalid")
        self.assertNotIn("Bcc", message)

    def test_changed_audience_blocks_queued_send(self):
        service = AlertService(self.db, self.store, settings(), smtp_factory=SMTP)
        self.addCleanup(service.close)
        service.enqueue("execution", {"status": "FAILED"})
        service.settings.lists[0]["recipients"] = ["different@example.invalid"]
        service.drain_pending()
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(
                connection.execute("SELECT state FROM alert_deliveries").fetchone()[0],
                "BLOCKED",
            )
        self.assertEqual(SMTP.calls, [])

    def test_operator_listing_and_failed_only_retry_do_not_send(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pyfinder.services.alert_delivery import main

        service = AlertService(self.db, self.store, settings(), smtp_factory=SMTP)
        self.addCleanup(service.close)
        service.enqueue("execution", {"status": "FAILED"})
        SMTP.behavior = "reject"
        service.drain_pending()
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--database", str(self.db), "list"]), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "FAILED")
        self.assertNotIn("recipient@example.invalid", output.getvalue())
        self.assertEqual(
            main(["--database", str(self.db), "retry-failed", "execution", "ops"]), 0
        )
        self.assertEqual(SMTP.calls.count("send"), 1)

    def test_final_attempt_cannot_borrow_required_native_attachment(self):
        service_root, _, first = record(self.root, status="FAILED")
        image = service_root / "products/event/current/products/intensity.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"first attempt only")
        service = AlertService(
            self.db,
            EvidenceStore(self.root / "native-evidence", service_root),
            settings(["intensity.jpg"]),
            smtp_factory=SMTP,
        )
        self.addCleanup(service.close)
        service.capture(first, {"status": "FAILED"}, execution_id="chain", final=False)
        _, _, second = record(self.root, sequence=2)
        image.unlink()
        service.capture(second, {"status": "SUCCESS"}, execution_id="chain", final=True)
        service.drain_pending()
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(
                connection.execute("SELECT state FROM alert_deliveries").fetchone()[0],
                "BLOCKED",
            )
        self.assertEqual(SMTP.calls, [])


class AlertAuditRegressionTests(unittest.TestCase):
    """Regressions at archive/restart boundaries found by independent audit."""

    def setUp(self):
        reset_smtp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_archived_sequence_captures_original_tree_not_new_current(self):
        service, event, row = record(self.root, status="FAILED")
        archive = service / ".service/archive/event-20260927T010203000000Z"
        archive.mkdir(parents=True)
        event.rename(archive / "service")
        record(self.root, sequence=2)
        row["observation"]["scope"] = "archives"
        row["observation"]["details"]["shared_paths"] = {
            "archive": "/different/host/runtime/shakemap/.service/archive/"
            + archive.name,
        }
        store = EvidenceStore(self.root / "evidence", service)
        captured = store.capture_shakemap(row)
        self.assertEqual(captured["metadata"]["internal_sequence"], 1)
        self.assertEqual(
            json.loads((Path(captured["directory"]) / "provenance.json").read_text())[
                "internal_sequence"
            ],
            1,
        )

    def test_incomplete_record_does_not_shadow_later_terminal_evidence(self):
        service_root, event, terminal = record(self.root)
        store = EvidenceStore(self.root / "evidence", service_root)
        service = AlertService(
            self.root / "alerts.sqlite", store, settings(), smtp_factory=SMTP
        )
        self.addCleanup(service.close)
        incomplete = dict(terminal, observation=None)
        prior = service.capture(
            incomplete,
            {"final_outcome": "INTERRUPTED"},
            execution_id="chain",
            final=False,
        )
        complete = service.capture(
            terminal, {"status": "SUCCESS"}, execution_id="chain", final=True
        )
        self.assertNotEqual(prior["directory"], complete["directory"])
        self.assertTrue(Path(prior["directory"]).exists())
        with sqlite3.connect(self.root / "alerts.sqlite") as connection:
            payload = json.loads(
                connection.execute("SELECT payload FROM alert_deliveries").fetchone()[0]
            )
        self.assertIn("provenance.json", payload["bundles"][-1]["files"])

    def test_root_alias_is_normalized_but_artifact_symlinks_are_refused(self):
        physical = self.root / "physical"
        physical.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(physical, target_is_directory=True)
        store = EvidenceStore(alias / "evidence", alias / "native")
        self.assertEqual(store.root, physical / "evidence")
        source = physical / "data_0"
        source.write_bytes(b"exact")
        link = physical / "linked-data"
        link.symlink_to(source)
        with self.assertRaises(ValueError):
            store.capture_finder("attempt", {"data_0": link})


class HumanAlertReportTests(unittest.TestCase):
    """Verify truthful labels and copied scientific values, not just SMTP calls."""

    def test_delay_header_uses_schedule_offsets_in_live_and_playback_messages(self):
        final_and_unknown = []
        for context, current, following in (
            ({"current_delay": 5.0, "minutes_until_next_update": 15.0}, 5, 15),
            ({"current_delay": 0.0, "nominal_next_delay": 5.0}, 0, 5),
            ({"current_delay": 1, "nominal_next_delay": None}, 1, None),
            ({"current_delay": 0}, 0, None),
        ):
            with self.subTest(context=context):
                message = render_message(settings(), {"event_context": context}, {})
                html = AlertHTML(message)
                values = []
                for text in (message.get_body(("plain",)).get_content(), html.text):
                    header = text.split("PyFinder", 1)[0]
                    scheduled, next_delay = header.split("Next delay")
                    self.assertIn("Scheduled delay", scheduled)
                    self.assertRegex(scheduled, rf"\b{current} min")
                    if following is None:
                        self.assertRegex(next_delay, r"[a-zA-Z]")
                        self.assertNotRegex(next_delay, r"\d")
                        values.append(next_delay.strip())
                    else:
                        self.assertRegex(next_delay, rf"\b{following} min")
                if following is None:
                    self.assertEqual(values[0], values[1])
                    final_and_unknown.append(values[0])

                header = True
                size = "11pt"
                for text, style in html.runs:
                    if text == "FinDer solution":
                        header = False
                    if text == "Note":
                        size = "8pt"
                    self.assertEqual(style.get("font-size"), size, text)
                    if header:
                        self.assertIn(style.get("font-weight", "normal"), ("normal", "400"))

        # A final scheduled update and a legacy record with no schedule differ.
        self.assertEqual(len(set(final_and_unknown)), 2)

    def assert_service(self, text, service, status, count=None):
        # A count elsewhere in the summary is no evidence for this service.
        summary = text.split("Service summary", 1)[1].split("\nNote", 1)[0]
        rows = [line for line in summary.splitlines() if line.startswith(service)]
        self.assertEqual(len(rows), 1, service)
        result = rows[0].removeprefix(service).lstrip(": ")
        self.assertTrue(result.startswith(status), rows[0])
        expected = [] if count is None else [str(count)]
        self.assertEqual(re.findall(r"\b\d+\b", result), expected, rows[0])

    def test_both_formats_separate_locations_and_show_each_provider_once(self):
        diagnostic = {
            "finder_solution": {"latitude": 37.0178, "magnitude": 7.6},
            "event_context": {
                "latitude": 37.2186, "magnitude": 7.7, "ESM_status": "Success",
                "service_summary": {
                    "ESM_ShakeMap": {"status": "empty", "normalized_count": 0},
                    "RRSM_PeakMotion": {"status": "success", "normalized_count": 8},
                    "EMSC_FeltReport": {"status": "failed"},
                    "USGS_ShakeMap": {"status": "disabled"},
                    "USGS_DYFI": {"status": "partial", "normalized_count": 17},
                },
            },
        }
        message = render_message(settings(), diagnostic, {})
        # Counts add an explanation to the Note in both formats. Its wording can change.
        without_counts = copy.deepcopy(diagnostic)
        for row in without_counts["event_context"]["service_summary"].values():
            row.pop("normalized_count", None)
        baseline = render_message(settings(), without_counts, {})
        for text, other in zip(bodies(message), bodies(baseline), strict=True):
            self.assertNotEqual(text.split("\nNote\n")[1], other.split("\nNote\n")[1])
            finder, rest = text.split("Authoritative earthquake parameters")
            reference, _ = rest.split("Service summary")
            self.assertIn("FinDer solution", finder)
            self.assertIn("37.0178", finder)
            self.assertIn("37.2186", reference)
            self.assert_service(text, "ESM ShakeMap", "No usable data", 0)
            self.assert_service(text, "RRSM peak motion", "Success", 8)
            self.assert_service(text, "EMSC felt reports", "Failed")
            self.assert_service(text, "USGS ShakeMap stations", "Disabled")
            self.assert_service(text, "USGS DYFI", "Partial success", 17)
            self.assert_service(text, "Local ShakeMap calculation", "N/A")

    def test_historical_http_only_status_does_not_imply_usable_observations(self):
        context = {
            "ESM_status": "Success",
            "usgs_provider_outcomes": {
                "USGS_ShakeMap": {"status_code": 503, "normalized_count": 4,
                                  "diagnostic": "private dependency details"},
            },
        }
        message = render_message(settings(), {"event_context": context}, {})
        for text in bodies(message):
            self.assert_service(text, "ESM ShakeMap", "Responded")
            self.assert_service(text, "USGS ShakeMap stations", "Partial success", 4)
            self.assert_service(text, "USGS DYFI", "N/A")
            self.assertNotIn("private dependency details", text)
            self.assertNotIn("Not contacted", text)

    def test_stopped_update_distinguishes_skipped_and_disabled_services(self):
        context = before_collection({"general": {"services-enabled": ["USGS_DYFI"]}})
        message = render_message(
            settings(), {"event_context": context, "final_outcome": "FAILED"}, {},
            host_free_bytes=1024**3,
        )
        for text in bodies(message):
            self.assert_service(text, "USGS DYFI", "Not contacted")
            self.assert_service(text, "ESM ShakeMap", "Disabled")
            self.assert_service(text, "Local ShakeMap calculation", "Not run")
            self.assertNotIn("N/A", text)

    def test_readable_fallback_distinguishes_native_and_local_outcomes(self):
        diagnostic = {
            "event_id": "same-calculation",
            "status": "SUCCESS",
            "final_outcome": "INTERRUPTED",
            "initial_configuration": "italy",
            "requested_configuration": "global",
            "selected_configuration": "global",
            "fallback_reason": "Missing <regional model>",
            "observed_at": "2026-09-27T12:34:56+02:00",
            "internal_sequence": 22,
            "action": "Review retained logs",
            "unknown_future_field": "not body content",
            "evidence": [{"unavailable": ["shake.log"]}],
        }
        previous = copy.deepcopy(diagnostic)
        message = render_message(settings(), diagnostic, {"service.log": b"log"})
        plain = message.get_body(preferencelist=("plain",)).get_content()
        html = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("INTERRUPTED", plain)
        self.assert_service(plain, "Local ShakeMap calculation", "SUCCESS")
        self.assertNotIn("2026-09-27", plain)
        self.assertNotIn("unknown_future_field", plain)
        self.assertNotIn("not body content", plain)
        self.assertIn("&lt;regional model&gt;", html)
        self.assertNotIn("shake.log", plain)
        self.assertEqual([part.get_filename() for part in message.iter_attachments()],
                         ["calculation-report.json"])
        finder = plain.split("FinDer solution")[1].split("Authoritative earthquake parameters")[0]
        self.assertTrue(finder.strip())
        self.assertNotIn("Magnitude", finder)
        self.assertEqual(diagnostic, previous)
        machine = next(message.iter_attachments())
        self.assertEqual(json.loads(machine.get_payload(decode=True)), diagnostic)

    def test_selected_summary_keeps_finder_and_earthquake_times_separate(
        self,
    ):
        from unittest import mock
        from pyfinder.findermanager import FinDerManager
        from pyfinder.finderutils import FinderEvent, FinderSolution

        manager = FinDerManager.__new__(FinDerManager)
        manager.logger = mock.Mock()
        manager.metadata = {
            "origin_time": "2026-09-27T12:00:00+02:00",
            "current_delay": 0.0,
            "magnitude": 4.2,
            "magnitude_type": "ML",
            "latitude": 45.0,
            "longitude": 7.0,
            "depth": 6.0,
        }
        solution = FinderSolution(
            event=FinderEvent(
                origin_time_epoch=123456789,
                latitude="46.1",
                longitude=7.1,
                depth=8.0,
                magnitude=5.6,
            )
        )
        original_event = copy.deepcopy(solution.event.__dict__)
        original_metadata = copy.deepcopy(manager.metadata)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            service = AlertService(
                root / "alerts.sqlite",
                EvidenceStore(root / "evidence", root / "native"),
                settings(),
                smtp_factory=SMTP,
            )
            self.addCleanup(service.close)
            manager.evidence_callback = lambda files: service.capture_finder(
                "private-token", files
            )
            service.capture_finder(
                "private-token",
                {
                    "event-context.json": json.dumps(manager.metadata).encode(),
                    "data_0": b"exact",
                },
            )
            manager._capture_selected_solution_summary(solution)
            service.enqueue("private-token", {"event_id": "event", "status": "SUCCESS"})
            with sqlite3.connect(root / "alerts.sqlite") as connection:
                report = json.loads(
                    connection.execute(
                        "SELECT payload FROM alert_deliveries"
                    ).fetchone()[0]
                )["diagnostic"]
            self.assertEqual(report["event_context"]["magnitude"], 4.2)
            self.assertEqual(report["finder_solution"]["magnitude"], 5.6)
            self.assertEqual(report["finder_solution"]["depth"], 8.0)
            self.assertEqual(report["finder_solution"]["latitude"], 46.1)
            self.assertNotIn("magnitude_type", report["finder_solution"])
            self.assertEqual(report["finder_solution"]["finder_origin_time_epoch"], 123456789)
            message = render_message(settings(), report, {})
            for text in bodies(message):
                _, rest = text.split("FinDer solution", 1)
                finder, reference = rest.split("Authoritative earthquake parameters", 1)
                for label, estimate, catalogue in (
                    ("Magnitude", 5.6, 4.2), ("Latitude", 46.1, 45.0),
                    ("Longitude", 7.1, 7.0), ("Depth (km)", 8.0, 6.0),
                ):
                    for block, expected in ((finder, estimate), (reference, catalogue)):
                        match = re.search(rf"^{re.escape(label)}[: ]+([\d.]+)", block, re.MULTILINE)
                        self.assertIsNotNone(match, label)
                        self.assertEqual(float(match.group(1)), expected, label)
                self.assertIn("1973-11-29 21:33:09", finder)
                self.assertNotIn("2026-09-27", finder)
                self.assertIn("2026-09-27 10:00:00", reference)
                self.assertNotIn("1973-11-29", reference)
                self.assertNotIn("123456789", text)
            self.assertEqual(solution.event.__dict__, original_event)
            self.assertEqual(manager.metadata, original_metadata)

    def test_unmaterialized_region_is_selection_not_a_claim_of_native_use(self):
        diagnostic = {
            "event_id": "event",
            "status": "FAILED",
            "selected_configuration": "italy",
            "requested_configuration": "italy",
            "materialized": False,
            "attempts": [
                {
                    "requested_configuration": "italy",
                    "selected_configuration": "italy",
                    "materialized": False,
                    "status": "FAILED",
                }
            ],
        }
        message = render_message(settings(), diagnostic, {})
        for text in bodies(message):
            self.assert_service(text, "Local ShakeMap calculation", "FAILED")
            self.assertNotIn("italy", text)
            self.assertRegex(text, r"(?m)^Origin \(UTC\)[^\d\n]+$")
        report = json.loads(next(message.iter_attachments()).get_payload(decode=True))
        self.assertEqual(report["selected_configuration"], "italy")
        self.assertIs(report["materialized"], False)
        self.assertEqual(report["attempts"], diagnostic["attempts"])

    def test_failed_product_gate_does_not_change_reported_native_exit(self):
        reason = "Missing test-product.png"
        message = render_message(
            settings(),
            {
                "status": "FAILED",
                "native_outcome": {"started": True, "exit_code": 0, "signal": None},
                "reason": reason,
            },
            {},
        )
        text = message.get_body(preferencelist=("plain",)).get_content()
        self.assert_service(text, "Local ShakeMap calculation", "FAILED")
        self.assertIn(reason, text)
        report = json.loads(next(message.iter_attachments()).get_payload(decode=True))
        self.assertEqual(report["native_outcome"]["exit_code"], 0)

    def test_absent_selected_values_are_not_filled_from_catalogue(self):
        for epoch, magnitude in ((None, None), (10**30, 7.7)):
            with self.subTest(epoch=epoch):
                message = render_message(settings(), {
                    "event_context": {"magnitude": 4.0},
                    "finder_solution": {
                        "physical_origin_time": "2023-02-06T01:17:35Z",
                        "finder_origin_time_epoch": epoch,
                        "magnitude": magnitude,
                    },
                }, {})
                for text in bodies(message):
                    finder, reference = text.split("Authoritative earthquake parameters")
                    self.assertNotIn("2023-02-06", finder)
                    self.assertIn("2023-02-06 01:17:35", reference)
                    self.assertRegex(reference, r"Magnitude\W+4\.0")
                    if magnitude is None:
                        self.assertRegex(finder, r"(?m)^Magnitude[^\d\n]+$")
                    else:
                        self.assertRegex(finder, r"Magnitude\W+7\.7")


if __name__ == "__main__":
    unittest.main()
