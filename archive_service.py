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
            SELECT l.code, COALESCE(a.label,b.label) AS label, m.name, l.created_at, l.accepted_at, l.closed_at, l.status
            FROM equipment_loans l LEFT JOIN equipment_assets a ON a.code=l.asset_code
            LEFT JOIN batteries b ON b.code=l.battery_code
            LEFT JOIN members m ON m.id=l.member_id
            WHERE l.created_at < %s AND (l.closed_at IS NULL OR l.closed_at >= %s)
            ORDER BY l.created_at, l.id
        """, (dates[1], dates[0])).fetchall()
        events = conn.execute("""
            SELECT e.code, a.label, e.action, e.created_at, m.name
            FROM equipment_activity_events e JOIN equipment_assets a USING(code)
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
            devices = conn.execute("""
                SELECT code, label, 'battery' AS kind FROM batteries
                UNION ALL
                SELECT code, label, kind FROM equipment_assets
                ORDER BY code
            """).fetchall()
            cycles = conn.execute("""
                SELECT discharged.code, count(*) AS cycles
                FROM battery_events discharged
                WHERE discharged.action='discharged'
                  AND discharged.created_at >= %s AND discharged.created_at < %s
                  AND EXISTS (
                    SELECT 1 FROM battery_events charged
                    WHERE charged.code=discharged.code AND charged.action='charged'
                      AND charged.id < discharged.id
                      AND NOT EXISTS (
                        SELECT 1 FROM battery_events previous_discharge
                        WHERE previous_discharge.code=discharged.code
                          AND previous_discharge.action='discharged'
                          AND previous_discharge.id > charged.id
                          AND previous_discharge.id < discharged.id
                      )
                  )
                GROUP BY discharged.code
            """, dates).fetchall()
            return dates, loans, events, assignments, [], [], devices, cycles
        attendance = conn.execute("""
            SELECT t.id, t.title, t.starts_at, t.kind, m.id AS member_id, m.name, p.attended
            FROM trainings t
            CROSS JOIN members m
            LEFT JOIN participation p ON p.training_id=t.id AND p.member_id=m.id
            WHERE t.starts_at >= %s AND t.starts_at < %s AND NOT t.cancelled
              AND m.active AND m.role IN ('member', 'coach')
            ORDER BY t.starts_at, t.id, m.name, m.id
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
    return dates, loans, events, assignments, attendance, confirmations, [], []


def date_label(value):
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.astimezone(ZONE).strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def render_report(conn, kind, begin, end, output):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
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
    dates, loans, events, assignments, attendance, confirmations, devices, cycles = report_data(conn, kind, begin, end)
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
        event_kinds = {"training": ("Tréning", colors.HexColor("#e5f3ea")),
                       "match": ("Zápas", colors.HexColor("#e7eefb")),
                       "meeting": ("Ostatné", colors.HexColor("#fff1d8"))}
        events_by_id = {}
        members_by_id = {}
        attendance_by_pair = {}
        for row in attendance:
            events_by_id[row["id"]] = row
            members_by_id[row["member_id"]] = row["name"]
            attendance_by_pair[(row["member_id"], row["id"])] = row["attended"]

        monthly_events = sorted(events_by_id.values(), key=lambda row: (row["starts_at"], row["id"]))
        event_numbers = {row["id"]: index for index, row in enumerate(monthly_events, 1)}
        event_kind_names = {row["id"]: event_kinds.get(row["kind"], ("Ostatné", colors.HexColor("#fff1d8")))[0]
                            for row in monthly_events}
        section("Kľúč udalostí", ["Č.", "Dátum", "Typ", "Udalosť"],
                [(event_numbers[row["id"]], date_label(row["starts_at"]), event_kind_names[row["id"]], row["title"])
                 for row in monthly_events], [28, 90, 72, 485])

        summary_rows = []
        attendance_cell_colors = []
        for member_id, member_name in sorted(members_by_id.items(), key=lambda item: item[1].casefold()):
            counts = {kind: [0, 0] for kind in ("training", "match", "meeting")}
            recorded_present = recorded_total = 0
            markers = []
            for event in monthly_events:
                state = attendance_by_pair.get((member_id, event["id"]))
                kind = event["kind"] if event["kind"] in counts else "meeting"
                if state is True:
                    counts[kind][0] += 1
                    counts[kind][1] += 1
                    recorded_present += 1
                    recorded_total += 1
                    markers.append("✓")
                elif state is False:
                    counts[kind][1] += 1
                    recorded_total += 1
                    markers.append("×")
                else:
                    markers.append("·")
            category_values = [f"{counts[kind][0]}/{counts[kind][1]}"
                               for kind in ("training", "match", "meeting")]
            percent = f"{round(100 * recorded_present / recorded_total)}%" if recorded_total else "—"
            summary_rows.append((member_name, *category_values, percent, *markers))

        if not monthly_events:
            story.append(Paragraph("V sledovanom mesiaci neboli naplánované žiadne udalosti.", normal))
        elif summary_rows:
            story.append(Paragraph("Dochádzka členov", heading))
            event_width = min(30, max(12, (769 - 250) / len(monthly_events)))
            widths = [112, 42, 42, 42, 42] + [event_width] * len(monthly_events)
            headers = ["Člen", "Tréningy", "Zápasy", "Ostatné", "Účasť", *[str(event_numbers[e["id"]]) for e in monthly_events]]
            cells = [[Paragraph(escape(str(value)), normal) for value in row]
                     for row in [headers, *summary_rows]]
            table = LongTable(cells, colWidths=widths, repeatRows=1, hAlign="LEFT")
            style = [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e2edf3")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.45, colors.HexColor("#738695")),
                ("ROWBACKGROUNDS", (0, 1), (4, -1), [colors.white, colors.HexColor("#f4f7f9")]),
                ("FONTSIZE", (5, 0), (-1, -1), 7),
                ("LEFTPADDING", (5, 0), (-1, -1), 1.5),
                ("RIGHTPADDING", (5, 0), (-1, -1), 1.5),
            ]
            for column, event in enumerate(monthly_events, 5):
                _, color = event_kinds.get(event["kind"], event_kinds["meeting"])
                style.append(("BACKGROUND", (column, 0), (column, -1), color))
            table.setStyle(TableStyle(style))
            story.append(table)
            story.append(Spacer(1, 5))
            story.append(Paragraph(
                "Súhrnné bunky uvádzajú prítomní/zaznamenaní. Percento počíta iba zaznamenanú účasť; "
                "chýbajúci zápis sa nezapočítava. V matici: ✓ prítomný, × neprítomný, · bez zápisu. "
                "Čísla udalostí odkazujú na kľúč vyššie; farba označuje typ udalosti.", normal))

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
        totals = {}
        for row in events:
            per_device = totals.setdefault(row["code"], {})
            per_device[row["action"]] = per_device.get(row["action"], 0) + 1
        cycle_counts = {row["code"]: row["cycles"] for row in cycles}

        def count(item, *actions):
            return sum(totals.get(item["code"], {}).get(action, 0) for action in actions)

        def details(item, *actions):
            return "; ".join(f"{label} {count(item, action)}" for action, label in actions
                              if count(item, action)) or "—"

        def identity(item):
            return item["code"], item["label"]

        def battery_row(item):
            return (*identity(item), count(item, "charged"), count(item, "discharged"), count(item, "unknown"), count(item, "used"),
                    cycle_counts.get(item["code"], 0),
                    details(item, ("damaged", "Poškodenia"), ("retired", "Vyradenia")),
                    details(item, ("stored", "Uskladnenia"), ("storage_exit", "Výdaje zo skladu")),
                    count(item, "note"))

        def drone_row(item):
            return (*identity(item), count(item, "flight"), count(item, "training"), count(item, "inspection"), count(item, "fault"),
                    count(item, "repair"), count(item, "maintenance"),
                    details(item, ("propeller_replacement", "Výmeny vrtúľ"), ("motor_replacement", "Výmeny motorov")),
                    details(item, ("assigned", "Pridelenia"), ("returned", "Vrátenia")),
                    details(item, ("retired", "Vyradenia"), ("note", "Poznámky")))

        def controller_row(item):
            return (*identity(item), count(item, "training"), count(item, "inspection", "battery_check"),
                    count(item, "fault"), details(item, ("repair", "Opravy"), ("maintenance", "Údržba")),
                    details(item, ("assigned", "Pridelenia"), ("returned", "Vrátenia")),
                    details(item, ("retired", "Vyradenia"), ("note", "Poznámky")))

        def charger_row(item):
            return (*identity(item), count(item, "inspection"), count(item, "fault"),
                    details(item, ("repair", "Opravy"), ("maintenance", "Údržba")),
                    details(item, ("assigned", "Pridelenia"), ("returned", "Vrátenia")),
                    details(item, ("retired", "Vyradenia"), ("note", "Poznámky")))

        tables = {
            "battery": ("Batérie", ["Kód", "Označenie", "Nabité", "Vybité", "Neznámy stav", "Použité", "Cykly*",
                                     "Poškodenia / vyradenia", "Skladové úkony", "Poznámky"],
                        [55, 115, 46, 46, 55, 46, 46, 100, 89, 127], battery_row),
            "drone": ("Drony", ["Kód", "Označenie", "Lety", "Tréningy", "Kontroly", "Poruchy", "Opravy",
                                 "Údržba", "Výmeny", "Pridelenia / vrátenia", "Vyradenia / poznámky"],
                      [55, 100, 38, 51, 53, 49, 49, 55, 90, 95, 115], drone_row),
            "controller": ("Ovládače", ["Kód", "Označenie", "Tréningy", "Kontroly", "Poruchy", "Opravy / údržba",
                                        "Pridelenia / vrátenia", "Vyradenia / poznámky"],
                           [55, 130, 58, 65, 58, 105, 110, 150], controller_row),
            "charger": ("Nabíjačky", ["Kód", "Označenie", "Kontroly", "Poruchy", "Opravy / údržba",
                                       "Pridelenia / vrátenia", "Vyradenia / poznámky"],
                        [55, 150, 65, 60, 110, 110, 155], charger_row),
        }
        inactive = []
        for kind_key, (name, columns, widths, make_row) in tables.items():
            kind_devices = [item for item in devices if item["kind"] == kind_key]
            active_devices = [item for item in kind_devices if totals.get(item["code"])]
            inactive.extend((kind_key, item) for item in kind_devices if not totals.get(item["code"]))
            if active_devices:
                section(name, columns, [make_row(item) for item in active_devices], widths)

        if not any(totals.values()):
            story.append(Paragraph("V sledovanom týždni neboli zaevidované žiadne úkony použitia ani servisu.", normal))
        story.append(Paragraph(
            "* Evidovaný cyklus znamená udalosť „Vybité“, ktorej predchádza nabitie bez medziľahlého vybitia. "
            "Nejde o výpočet úplných ekvivalentných cyklov podľa kapacity batérie.", normal))
        if inactive:
            story.append(Paragraph("Zariadenia bez záznamu v sledovanom týždni", heading))
            for kind_key, (name, _, _, _) in tables.items():
                codes = [item["code"] for item_kind, item in inactive if item_kind == kind_key]
                if codes:
                    story.append(Paragraph(f"{escape(name)}: {escape(', '.join(codes))}", normal))
    else:
        section("Potvrdenia dokumentov", ["Dokument", "Člen", "Potvrdené do konca obdobia"],
                [(r["title"], r["name"], date_label(r["created_at"]) if r["created_at"] else "Bez potvrdenia")
                 for r in confirmations], [188, 170, 157])

    def footer(canvas, doc):
        canvas.setFont("HubSans", 8)
        canvas.drawString(40, 23, "Interná klubová evidencia")
        canvas.drawRightString(doc.pagesize[0] - 40, 23, f"Strana {doc.page}")

    page_size = landscape(A4)
    SimpleDocTemplate(output, pagesize=page_size, leftMargin=36, rightMargin=36, topMargin=32,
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
