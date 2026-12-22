"""Terminal email rendering and finite SMTP delivery, separate from science.

Only this boundary sees SMTP credentials. Callers pass a safe diagnostic
projection and immutable attachments; neither scientific configuration nor
application logs should contain the settings object.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import make_msgid
import html
import json
import math
import os
from pathlib import Path
import re
import smtplib
import ssl

from pyfinder.pyfinderconfig import (
    EMSC_FELT_REPORT_SERVICE,
    ESM_SHAKEMAP_SERVICE,
    RRSM_PEAK_MOTION_SERVICE,
    USGS_DYFI_SERVICE,
    USGS_SHAKEMAP_SERVICE,
)
from pyfinder.services.alert_evidence import provider_summary


@dataclass(frozen=True)
class AlertSettings:
    host: str
    port: int
    sender: str
    lists: list[dict] = field(repr=False)
    subject: str | None = None
    security: str = "starttls"
    timeout: float = 30.0
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)


def load_alert_settings(path=None):
    """An absent explicit path disables delivery; invalid files fail startup.

    Never include supplied values or parser excerpts in an error. The JSON is
    operator-owned and deliberately separate from the FinDer configuration.
    """
    if path is None:
        return None

    try:
        supplied = Path(path)
        if not supplied.is_absolute():
            raise ValueError()
        data = json.loads(supplied.read_text(encoding="utf-8"))
        # Keep the established operator file and recipient fields. Optional
        # named lists extend that file; operators need not migrate secrets to
        # a second configuration format merely to enable terminal delivery.
        legacy_keys = {"smtp_server", "smtp_port", "from", "to", "password", "address",
                       "subject", "alert_lists", "security", "timeout"}
        if isinstance(data, dict) and "smtp_server" in data:
            if set(data) - legacy_keys:
                raise ValueError()
            recipients = data.get("to")
            if isinstance(recipients, str):
                recipients = [recipients]
            data = {
                "host": data.get("smtp_server"), "port": data.get("smtp_port"),
                "sender": data.get("from"), "subject": data.get("subject"),
                "username": data.get("from"), "password": data.get("password"),
                "security": data.get("security", "starttls"),
                "timeout": data.get("timeout", 30),
                "lists": data.get("alert_lists", [{
                    "name": "default", "recipients": recipients,
                    "outcomes": ["SUCCESS", "FAILED"], "required_attachments": [],
                }]),
            }
        allowed = {"host", "port", "sender", "lists", "security", "timeout", "username", "password", "subject"}
        if not isinstance(data, dict) or set(data) - allowed:
            raise ValueError()
        settings = AlertSettings(**data)
        if not isinstance(settings.host, str) or not settings.host or any(c.isspace() or c in "@/\\" for c in settings.host):
            raise ValueError()
        if type(settings.port) is not int or not 1 <= settings.port <= 65535:
            raise ValueError()
        if settings.security not in {"starttls", "tls"}:
            raise ValueError()
        if isinstance(settings.timeout, bool) or not math.isfinite(settings.timeout) or not 0 < settings.timeout <= 300:
            raise ValueError()
        if settings.subject is not None and (
            not isinstance(settings.subject, str) or any(c in settings.subject for c in "\r\n")
        ):
            raise ValueError()
        if bool(settings.username) != bool(settings.password) or any(
            value is not None and not isinstance(value, str)
            for value in (settings.username, settings.password)
        ):
            raise ValueError()
        if not isinstance(settings.lists, list) or not settings.lists:
            raise ValueError()
        names = set()
        addresses = [settings.sender]
        for audience in settings.lists:
            if set(audience) != {"name", "recipients", "outcomes", "required_attachments"}:
                raise ValueError()
            name = audience["name"]
            if not isinstance(name, str) or not name or name in names:
                raise ValueError()
            names.add(name)
            if not audience["recipients"] or not isinstance(audience["recipients"], list):
                raise ValueError()
            addresses.extend(audience["recipients"])
            if not isinstance(audience["outcomes"], list) or not audience["outcomes"] or not set(audience["outcomes"]) <= {"SUCCESS", "FAILED", "INTERRUPTED", "UNKNOWN"}:
                raise ValueError()
            if not isinstance(audience["required_attachments"], list) or not all(
                isinstance(label, str) and label for label in audience["required_attachments"]
            ):
                raise ValueError()
        for address in addresses:
            if not isinstance(address, str) or address.count("@") != 1 or any(
                c.isspace() or c in "<>,;" for c in address
            ):
                raise ValueError()
        return settings
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Alert configuration is invalid; check the documented JSON settings") from None


def email_attachment(name):
    """Apply the same exclusions to raw bundle names and queued email filenames.

    The full service observation embeds provenance, including host paths and
    helper output. Keep it with the original logs and provenance on the host.
    """
    return not name.endswith((
        ".log", "provenance.json", "observation.json", "event.xml",
        "event_dat.xml", "rupture.json", "product-manifest.json",
    ))


def _alert_subject(diagnostic, context):
    """Use the provider snapshot for this update, independent of FinDer results."""
    event_id = context.get("event_id") or diagnostic.get("source_event_id")
    if not event_id:
        # Older queued reports only retained the scheduled calculation ID.
        event_id = re.sub(r"_t[0-9]{5,}$", "", str(diagnostic.get("event_id") or ""))
    region = context.get("region")

    def field(value, fallback):
        if value is None:
            return fallback
        # The region is external text. Keep it on a single email header line.
        return " ".join(str(value).split()) or fallback

    magnitude = field(context.get("magnitude"), "")
    return " ".join((
        "pyFinder", field(event_id, "Event ID unavailable"),
        f"M{magnitude}" if magnitude else "Magnitude unavailable",
        field(region, "Region unavailable"),
    ))


def _service_rows(context):
    """Describe observations before merging, independently of the local map job."""
    services = {
        ESM_SHAKEMAP_SERVICE: "ESM ShakeMap",
        RRSM_PEAK_MOTION_SERVICE: "RRSM peak motion",
        EMSC_FELT_REPORT_SERVICE: "EMSC felt reports",
        USGS_SHAKEMAP_SERVICE: "USGS ShakeMap stations",
        USGS_DYFI_SERVICE: "USGS DYFI",
    }
    labels = {
        "success": "Success",
        "partial": "Partial success",
        "failed": "Failed",
        "empty": "No usable data",
        "disabled": "Disabled in settings",
        "not_contacted": "Not contacted",
        "unavailable": "N/A",
    }
    summary = dict(context.get("service_summary") or {})
    # Some queued alerts already have complete USGS outcomes but predate
    # service_summary. Use their recorded results without requerying anyone.
    for key, outcome in (context.get("usgs_provider_outcomes") or {}).items():
        if key not in summary:
            summary[key] = provider_summary(outcome)
    legacy = {ESM_SHAKEMAP_SERVICE: "ESM_status", RRSM_PEAK_MOTION_SERVICE: "RRSM_status"}
    for key in dict.fromkeys([*services, *summary]):
        result = summary.get(key)
        status = "N/A"
        count = None
        if result is not None:
            status = labels.get(result.get("status"), "N/A")
            if result.get("status") == "unavailable" and result.get("status_code") == 200:
                status = "Responded, data not checked"
            count = result.get("normalized_count")
        elif key in legacy and context.get(legacy[key]):
            # Older snapshots record HTTP status alone. Never infer counts
            # or today's enabled services from those historical records.
            old = context[legacy[key]]
            status = "Responded, usable data unknown" if old == "Success" else "N/A"
        yield (services.get(key, key), status, str(count) if count is not None else "—")


def render_message(settings, diagnostic, attachments, *, message_id=None, host_free_bytes=None):
    """Render the same three sections in both formats. Keep diagnostics in JSON."""
    event_id = str(diagnostic.get("event_id") or "Unavailable")
    outcome = str(diagnostic.get("final_outcome") or diagnostic.get("status") or "UNKNOWN")
    if any(character in event_id + outcome for character in "\r\n"):
        raise ValueError("Alert header identity contains a newline")

    def known(value):
        return "Unavailable" if value is None or value == "" else str(value)

    def utc_time(value, *, epoch=False):
        if value is None:
            return "Unavailable"
        try:
            if epoch:
                parsed = datetime.fromtimestamp(value, timezone.utc)
            else:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return "Unavailable (source timezone unspecified)"
            return parsed.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
        except (TypeError, ValueError, OverflowError, OSError):
            return "Unavailable (invalid source timestamp)"

    context = diagnostic.get("event_context") or {}
    selected = diagnostic.get("finder_solution") or {}
    fields = (("magnitude", "Magnitude"), ("latitude", "Latitude"),
              ("longitude", "Longitude"), ("depth", "Depth (km)"))
    if selected:
        assigned = utc_time(selected.get("finder_origin_time_epoch"), epoch=True)
        finder = [("FinDer origin time (UTC)", assigned)]
        finder.extend((label, known(selected.get(key))) for key, label in fields)
    else:
        finder = [("Solution", "Unavailable for this attempt")]
    if any(name.endswith("finder_rupture_list_0") for name in attachments):
        finder.append(("Rupture geometry", "Attached in finder_rupture_list_0"))

    # FinDer's internal identifier is a processing time. Only authoritative
    # earthquake metadata can supply the physical origin displayed here.
    if "origin_time_epoch" in diagnostic:
        origin = utc_time(diagnostic["origin_time_epoch"], epoch=True)
    else:
        origin = utc_time(context.get("origin_time") or selected.get("physical_origin_time"))
    earthquake = [("Origin (UTC)", origin)]
    earthquake.extend((label, known(context.get(key))) for key, label in fields)
    if context.get("magnitude_type"):
        earthquake.insert(2, ("Magnitude type", str(context["magnitude_type"])))
    if context.get("region"):
        earthquake.append(("Region", str(context["region"])))

    def minutes(value):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return f"{value} minute" if value == 1 else f"{value} minutes"

    header = []
    if context.get("current_delay") is not None:
        # Both keys hold the next scheduled offset, never a countdown from
        # delivery. A final update has an explicit null, unlike older records.
        following = "Unknown"
        for key in ("nominal_next_delay", "minutes_until_next_update"):
            if key in context:
                following = minutes(context[key]) if context[key] is not None else "None scheduled"
                break
        header.append(f"Scheduled delay: {minutes(context['current_delay'])} · Next delay: {following}")
    header.append(f"PyFinder {event_id} · {outcome}")
    updates = []
    # Local workflow completion and the ShakeMap service can disagree.
    # A fallback to global deserves a visible explanation even on success.
    if diagnostic.get("fallback_reason"):
        updates.append(f"Global fallback: {diagnostic['fallback_reason']}")
    for key in ("reason", "local_error"):
        if diagnostic.get(key):
            updates.append(str(diagnostic[key]))

    plain = [*header, *updates]
    # Set the size on tables and headings too. Mail clients often give these
    # their own default sizes even when the body declares a font.
    font = "font-family:Arial,sans-serif;font-size:11pt;line-height:1.4"
    rich = [f'<html><body style="{font};color:#183240;max-width:640px">']
    header_text = "<br>".join(html.escape(line) for line in header)
    rich.append(f'<div style="{font};font-weight:normal;margin:0 0 12pt">{header_text}</div>')
    rich.extend(f"<p>{html.escape(line)}</p>" for line in updates)

    def section(heading, rows, headers=()):
        plain.append("\n" + heading)
        rich.append(f'<h2 style="{font};color:#125d56;margin:12pt 0 4pt">{html.escape(heading)}</h2>')
        rich.append(f'<table width="100%" cellpadding="6" cellspacing="0" style="{font};text-align:left">')
        if headers:
            rich.append('<tr bgcolor="#e5efee">' + "".join(
                f'<th scope="col" align="left">{html.escape(text)}</th>' for text in headers
            ) + "</tr>")
        for row in rows:
            line = f"{row[0]}: {row[1]}"
            if len(row) == 3 and row[2] != "—":
                unit = "observation" if row[2] == "1" else "observations"
                line += f" ({row[2]} {unit})"
            plain.append(line)
            rich.append(f'<tr><th scope="row" align="left">{html.escape(row[0])}</th>')
            rich.extend(f"<td>{html.escape(value)}</td>" for value in row[1:])
            rich.append("</tr>")
        rich.append("</table>")

    section("FinDer solution", finder)
    section("Authoritative earthquake parameters", earthquake)
    services = list(_service_rows(context))
    job = diagnostic.get("status") or "N/A"
    if context.get("collection_started") is False:
        job = "Not run"
    if job != "N/A" and diagnostic.get("materialized") and diagnostic.get("selected_configuration"):
        job += f" ({diagnostic['selected_configuration']})"
    services.append(("Local ShakeMap calculation", job, "—"))
    section("Service summary", services, ("Service", "Status", "Observations"))

    if host_free_bytes is None:
        remaining = "N/A"
    elif host_free_bytes < 1024**3:
        remaining = f"{host_free_bytes / 1024**2:.1f} MiB"
    else:
        remaining = f"{host_free_bytes / 1024**3:,.1f} GiB"
    notes = [f"Host disk space remaining: {remaining}."]
    if context.get("collection_started") is False:
        notes.append("This update stopped before PyFinder could request observations.")
    if any(row[1] == "N/A" for row in services):
        notes.append("N/A in the service summary means PyFinder could not confirm "
                     "the result for this update. The service may be working normally.")
    if any(row[2] != "—" for row in services):
        notes.append("Counts show usable observations before merging data from different services.")
    paragraphs = [
        " ".join(notes),
        "Do not reply to this email. Contact your EEW support group.",
    ]
    plain.extend(["", "Note", "\n\n".join(paragraphs)])
    rich.append(
        '<div style="margin-top:14pt;padding:8pt 10pt;border-left:3px solid #52847f;'
        'background-color:#f2f6f6;color:#354c52;font-size:8pt;line-height:1.5">'
        '<strong>Note</strong>'
    )
    for paragraph in paragraphs:
        rich.append(f'<p style="font-size:8pt;margin:4pt 0 0">{html.escape(paragraph)}</p>')
    rich.append("</div></body></html>")

    message = EmailMessage()
    message["From"] = settings.sender
    message["To"] = settings.sender
    # Older configuration files can contain a fixed subject. The provider
    # identity now applies to every audience and every workflow outcome.
    message["Subject"] = _alert_subject(diagnostic, context)
    message["Message-ID"] = message_id or make_msgid()
    message.set_content("\n".join(plain))
    message.add_alternative("".join(rich), subtype="html")
    for name, contents in attachments.items():
        if email_attachment(name):
            message.add_attachment(contents, maintype="application", subtype="octet-stream", filename=name)
    message.add_attachment(json.dumps(diagnostic, indent=2).encode(), maintype="application",
                           subtype="json", filename="calculation-report.json")
    return message


def deliver_message(settings, recipients, message, *, smtp_factory=None):
    """Classify definite rejection separately from unknown completion.

    Once DATA may have reached the server, disconnect/timeout does not prove
    non-delivery. The durable caller retains UNKNOWN and never auto-replays it.
    Recipient addresses and server response text never enter returned diagnostics.
    """
    client = None
    sending = False
    try:
        factory = smtp_factory or (smtplib.SMTP_SSL if settings.security == "tls" else smtplib.SMTP)
        options = {"timeout": settings.timeout}
        if settings.security == "tls":
            options["context"] = ssl.create_default_context()
        client = factory(settings.host, settings.port, **options)
        if settings.security == "starttls":
            client.starttls(context=ssl.create_default_context())
        if settings.username:
            client.login(settings.username, settings.password)

        sending = True
        refused = client.send_message(message, from_addr=settings.sender, to_addrs=list(recipients))
        return {"state": "PARTIAL" if refused else "SENT", "refused_count": len(refused)}
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
        return {"state": "FAILED", "reason": "SMTP explicitly rejected delivery"}
    except (OSError, smtplib.SMTPException):
        return {"state": "UNKNOWN" if sending else "FAILED", "reason": "SMTP completion unknown" if sending else "SMTP connection or authentication failed"}
    finally:
        if client is not None:
            # QUIT failure after an acknowledged send cannot undo acceptance.
            try:
                client.close()
            except (OSError, smtplib.SMTPException):
                pass


def configured_alert_settings(*, environment=None):
    """Resolve the existing private config locations, with an optional override.

    An empty override explicitly disables mail, including when a legacy config
    is installed. This is useful for confined verification. No discovery occurs
    at module import, and no file contents are included in diagnostics.
    """
    environment = os.environ if environment is None else environment
    if "PYFINDER_ALERT_CONFIG" in environment:
        explicit = environment["PYFINDER_ALERT_CONFIG"]
        return load_alert_settings(explicit) if explicit else None
    module = Path(__file__).resolve().parent
    for directory in (module, module.parent):
        candidate = directory / ".pyfinder_alert_config.json"
        if candidate.exists():
            return load_alert_settings(candidate)
    return None
