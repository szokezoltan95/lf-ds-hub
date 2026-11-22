"""Server-side archive storage, scheduled jobs and PDF reports."""

import logging
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from psycopg.conninfo import conninfo_to_dict

LOG = logging.getLogger(__name__)
ZONE = ZoneInfo("Europe/Bratislava")
KINDS = {"database": "dump.age", "weekly": "pdf", "monthly": "pdf"}
FILENAME = re.compile(r"(database|weekly|monthly)-([0-9-]{10})-(\d{8}T\d{12}Z)-([a-f0-9]{12})\.(dump\.age|pdf)")
RETENTION = timedelta(days=30)
EQUIPMENT_ACTIONS = dict(
    assigned="Pridelenie", returned="Vrátenie", inspection="Kontrola", training="Použitie na tréningu",
    fault="Porucha", repair="Oprava", maintenance="Údržba", propeller_replacement="Výmena vrtule",
    motor_replacement="Výmena motora", battery_check="Kontrola batérie", retired="Vyradenie",
    note="Poznámka", used="Použitie", charged="Nabitie", discharged="Vybitie",
    stored="Uskladnenie", storage_exit="Vydanie zo skladu", damaged="Poškodenie",
)


def root():
    path = os.environ.get("HUB_ARCHIVE_DIR")
    if not path:
        raise RuntimeError("Úložisko záloh nie je nastavené.")
    directory = Path(path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory


def file_kind(name):
    match = FILENAME.fullmatch(name)
    if match and KINDS[match[1]] == match[5]:
        return match[1]
    return None


def list_files():
    rows = []
    for path in root().iterdir():
        kind = file_kind(path.name)
        if kind and path.is_file() and not path.is_symlink():
            try:
                stats = path.stat()
            except FileNotFoundError:
                continue
            rows.append(dict(name=path.name, kind=kind, period=path.name.split("-", 1)[1][:10],
                             size=stats.st_size,
                             created_at=datetime.fromtimestamp(stats.st_mtime, timezone.utc)))
    return sorted(rows, key=lambda row: (row["created_at"], row["name"]), reverse=True)


@contextmanager
def job_lock():
    with (root() / ".lock").open("a") as lock:
        flock(lock, LOCK_EX | LOCK_NB)
        yield


def period(kind, start):
    if kind == "weekly":
        return start, start + timedelta(days=7)
    if kind == "monthly":
        return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, start + timedelta(days=1)


def default_start(kind, today):
    if kind == "weekly":
        return today - timedelta(days=today.weekday() + 7)
    if kind == "monthly":
        return (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    return today


def database_configured():
    return bool(os.environ.get("HUB_ARCHIVE_AGE_RECIPIENT", "").strip())


def dump_database(output):
    recipient = os.environ["HUB_ARCHIVE_AGE_RECIPIENT"].strip()
    options = conninfo_to_dict(os.environ["HUB_DATABASE_URL"]) if os.environ.get("HUB_DATABASE_URL") else {
        "host": "db", "dbname": "hub", "user": "hub", "password": os.environ["POSTGRES_PASSWORD"],
    }
    env = dict(os.environ, PGCONNECT_TIMEOUT="5")
    env.update({("PGDATABASE" if key == "dbname" else "PG" + key.upper()): value
                for key, value in options.items()})
    with subprocess.Popen(["pg_dump", "--format=custom", "--no-password"], stdout=subprocess.PIPE, env=env) as dump:
        try:
            subprocess.run(["age", "--encrypt", "-r", recipient], stdin=dump.stdout,
                           stdout=output, timeout=1800, check=True)
            dump.stdout.close()
            if dump.wait(timeout=10):
                raise RuntimeError("pg_dump zlyhal.")
        finally:
            if dump.poll() is None:
                dump.kill()


def report_data(conn, kind, begin, end):
    dates = (datetime.combine(begin, time.min, ZONE), datetime.combine(end, time.min, ZONE))
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        loans = conn.execute("""
            SELECT l.code, a.label, m.name, l.created_at, l.accepted_at, l.closed_at, l.status
            FROM equipment_loans l JOIN equipment_assets a USING(code)
            LEFT JOIN members m ON m.id=l.member_id
            WHERE l.created_at < %s AND (l.closed_at IS NULL OR l.closed_at >= %s)
            ORDER BY l.created_at, l.id
        """, (dates[1], dates[0])).fetchall()
        events = conn.execute("""
            SELECT e.code, a.label, e.action, e.created_at, m.name
            FROM equipment_events e JOIN equipment_assets a USING(code)
            LEFT JOIN members m ON m.id=e.member_id
            WHERE e.created_at >= %s AND e.created_at < %s
            UNION ALL
            SELECT e.code, b.label, e.action, e.created_at, NULL
            FROM battery_events e JOIN batteries b USING(code)
            WHERE e.created_at >= %s AND e.created_at < %s
            ORDER BY created_at, code, action
        """, dates * 2).fetchall()
        assignments = conn.execute("""
            SELECT current.code, a.label, m.name, current.created_at
            FROM (
                SELECT DISTINCT ON (code) code, member_id, action, created_at
                FROM equipment_events WHERE action IN ('assigned','returned','retired')
                AND created_at < %s ORDER BY code, created_at DESC, id DESC
            ) current JOIN equipment_assets a USING(code)
            LEFT JOIN members m ON m.id=current.member_id
            WHERE current.action='assigned' ORDER BY current.code
        """, (dates[1],)).fetchall()
        if kind == "weekly":
            return dates, loans, events, assignments, [], []
        attendance = conn.execute("""
            SELECT t.id, t.title, t.starts_at, m.name, p.attended
            FROM trainings t LEFT JOIN participation p ON p.training_id=t.id
            LEFT JOIN members m ON m.id=p.member_id
            WHERE t.starts_at >= %s AND t.starts_at < %s AND NOT t.cancelled
            ORDER BY t.starts_at, t.id, m.name
        """, dates).fetchall()
        confirmations = conn.execute("""
            WITH eligible AS (
                SELECT m.id, m.name FROM members m
                WHERE m.active AND m.password_hash IS NOT NULL AND m.role IN ('member','coach')
                AND (SELECT count(DISTINCT g.permission) FROM role_grants g
                     WHERE g.role_key=ANY(m.club_roles) AND g.permission IN (
                         'documents.open','documents.files.list','documents.files.acknowledge')) = 3
            )
            SELECT d.title, e.name, a.created_at
            FROM documents d CROSS JOIN eligible e
            LEFT JOIN document_acknowledgements a ON a.document_id=d.id AND a.member_id=e.id
                AND a.created_at < %s
            WHERE d.requires_acknowledgement AND d.created_at < %s
            ORDER BY d.title, e.name, e.id
        """, (dates[1], dates[1])).fetchall()
    return dates, loans, events, assignments, attendance, confirmations


def date_label(value):
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.astimezone(ZONE).strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def render_report(conn, kind, begin, end, output):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    bold = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    pdfmetrics.registerFont(TTFont("HubSans", regular))
    pdfmetrics.registerFont(TTFont("HubSansBold", bold))
    normal = ParagraphStyle("normal", fontName="HubSans", fontSize=8, leading=11, splitLongWords=True)
    heading = ParagraphStyle("heading", parent=normal, fontName="HubSansBold", fontSize=11, leading=15,
                             spaceBefore=12, spaceAfter=6, keepWithNext=True)
    title_style = ParagraphStyle("title", parent=heading, fontSize=16, leading=21)
    title = "Týždenná evidencia vybavenia" if kind == "weekly" else "Mesačný výkaz klubovej evidencie"
    dates, loans, events, assignments, attendance, confirmations = report_data(conn, kind, begin, end)
    cutoff = dates[1]
    story = [Paragraph("Drone Soccer LF TUKE", normal), Paragraph(title, title_style),
             Paragraph(f"{date_label(begin)} – {date_label(end - timedelta(days=1))}", normal),
             Paragraph(f"Vytvorené {date_label(datetime.now(ZONE))}", normal), Spacer(1, 4)]

    def section(title, columns, rows, widths):
        story.append(Paragraph(escape(title), heading))
        if not rows:
            story.append(Paragraph("Bez záznamov.", normal))
            return
        cells = [[Paragraph(escape(str(value if value is not None else "—")), normal) for value in row]
                 for row in [columns, *rows]]
        table = LongTable(cells, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e2edf3")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, 0), 0.45, colors.HexColor("#738695")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f7f9")]),
        ]))
        story.append(table)

    if kind == "monthly":
        statuses = {True: "Prítomný", False: "Neprítomný", None: "Bez zápisu"}
        section("Dochádzka", ["Podujatie", "Dátum", "Člen", "Stav"],
                [(r["title"], date_label(r["starts_at"]), r["name"], statuses[r["attended"]])
                 for r in attendance], [158, 102, 156, 99])

    loan_rows = []
    for row in loans:
        accepted = row["accepted_at"] if row["accepted_at"] and row["accepted_at"] < cutoff else None
        closed = row["closed_at"] if row["closed_at"] and row["closed_at"] < cutoff else None
        if closed:
            status = "Vrátené" if row["status"] == "returned" else "Zrušené"
        else:
            status = "Otvorená" if accepted else "Čaká na prevzatie"
        loan_rows.append((row["code"], row["name"], date_label(row["created_at"]),
                          date_label(accepted), date_label(closed), status))
    section("Výpožičky a stav ku koncu obdobia", ["Kód", "Člen", "Založenie", "Prevzatie", "Ukončenie", "Stav"],
            loan_rows, [64, 117, 85, 85, 85, 79])
    section("Dlhodobé pridelenia ku koncu obdobia", ["Kód", "Vybavenie", "Člen", "Od"],
            [(r["code"], r["label"], r["name"], date_label(r["created_at"])) for r in assignments],
            [70, 166, 177, 102])
    if kind == "weekly":
        # One row per item and action rather than every individual scan.
        totals = {}
        for row in events:
            key = (row["code"], row["label"], row["action"])
            totals[key] = totals.get(key, 0) + 1
        section("Použitie a servis vybavenia", ["Kód", "Vybavenie", "Udalosť", "Počet"],
                [(code, label, EQUIPMENT_ACTIONS.get(action, action), count)
                 for (code, label, action), count in sorted(totals.items())], [70, 215, 175, 55])
        section("Poruchy, poškodenia a opravy", ["Dátum", "Kód", "Vybavenie", "Udalosť"],
                [(date_label(r["created_at"]), r["code"], r["label"], EQUIPMENT_ACTIONS[r["action"]])
                 for r in events if r["action"] in {"fault", "damaged", "repair", "retired"}],
                [102, 70, 198, 145])
    else:
        section("Potvrdenia dokumentov", ["Dokument", "Člen", "Potvrdené do konca obdobia"],
                [(r["title"], r["name"], date_label(r["created_at"]) if r["created_at"] else "Bez potvrdenia")
                 for r in confirmations], [188, 170, 157])

    def footer(canvas, doc):
        canvas.setFont("HubSans", 8)
        canvas.drawString(40, 23, "Interná klubová evidencia")
        canvas.drawRightString(A4[0] - 40, 23, f"Strana {doc.page}")

    SimpleDocTemplate(output, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=32,
                      bottomMargin=40, title=title).build(story, onFirstPage=footer, onLaterPages=footer)


def generate(connect, kind, start):
    directory = root()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{kind}-{start.isoformat()}-{stamp}-{uuid4().hex[:12]}.{KINDS[kind]}"
    with NamedTemporaryFile(dir=directory, prefix=".partial-", delete=False) as output:
        temporary = Path(output.name)
        try:
            if kind == "database":
                dump_database(output)
            else:
                with connect() as conn:
                    render_report(conn, kind, *period(kind, start), output)
            output.flush()
            if output.tell() <= 0:
                raise RuntimeError("Výstup je prázdny.")
            os.fsync(output.fileno())
            temporary.rename(directory / name)
        finally:
            temporary.unlink(missing_ok=True)
    return name


def run_automatic(connect, now):
    with job_lock():
        directory = root()
        cutoff = now.timestamp() - RETENTION.total_seconds()
        for row in list_files():
            if row["kind"] == "database" and row["created_at"].timestamp() <= cutoff:
                (directory / row["name"]).unlink(missing_ok=True)
        for path in directory.glob(".partial-*"):
            path.unlink(missing_ok=True)
        for kind in KINDS:
            if kind == "database" and not database_configured():
                continue
            day = (now - timedelta(hours=2 if kind == "database" else 3)).date()
            start = default_start(kind, day)
            marker = directory / (".last-" + kind)
            if marker.exists() and marker.read_text().strip() == start.isoformat():
                continue
            try:
                name = generate(connect, kind, start)
                temporary = marker.with_suffix(".tmp")
                temporary.write_text(start.isoformat() + "\n")
                temporary.replace(marker)
                LOG.info("Archive created: %s", name)
            except Exception:
                LOG.exception("Scheduled archive job failed: %s", kind)


def worker(connect, stop):
    while not stop.is_set():
        try:
            run_automatic(connect, datetime.now(ZONE))
        except BlockingIOError:
            pass
        except Exception:
            LOG.exception("Archive maintenance failed")
        stop.wait(300)
