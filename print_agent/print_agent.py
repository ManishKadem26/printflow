"""PrintFlow print agent: runs on the shop PC that has the printers installed.

It asks the PrintFlow backend for paid orders, downloads the files and prints them
silently on the right printer (B&W jobs on one printer, colour jobs on the other),
then marks the order as printed. Uses only the Python standard library.

Commands (run from this folder):
    python print_agent.py printers                 list the printers Windows knows about
    python print_agent.py test                     print a test page on both printers
    python print_agent.py test --printer canon     print a test page on one printer
    python print_agent.py print FILE [options]     print any PDF / image / Word file directly
    python print_agent.py run                      watch for new orders and print them (default)

Settings are read from config.ini next to this file (copy config.example.ini).
PDF and image printing uses SumatraPDF (free); Word files are converted to PDF with Microsoft Word.
"""

import argparse
import configparser
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.ini")
LOG_PATH = os.path.join(HERE, "print_agent.log")
RETRY_FAILED_AFTER = 600  # seconds before a failed order is tried again
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class AgentError(Exception):
    pass


def log(msg: str) -> None:
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def load_config() -> dict:
    cp = configparser.ConfigParser()
    if not os.path.exists(CONFIG_PATH):
        raise AgentError(f"config.ini not found. Copy config.example.ini to config.ini in {HERE} and fill it in.")
    cp.read(CONFIG_PATH, encoding="utf-8")
    s = cp["printflow"] if cp.has_section("printflow") else {}
    return {
        "backend_url": (s.get("backend_url") or "").strip().rstrip("/"),
        "staff_pin": (s.get("staff_pin") or "").strip(),
        "bw_printer": (s.get("bw_printer") or "").strip(),
        "color_printer": (s.get("color_printer") or "").strip(),
        "sumatra_path": (s.get("sumatra_path") or "").strip(),
        "poll_seconds": max(5, int((s.get("poll_seconds") or "15").strip() or 15)),
    }


# ---------------------------------------------------------------------------
# Printers
# ---------------------------------------------------------------------------
def installed_printers() -> list[str]:
    cmd = ["powershell", "-NoProfile", "-Command",
           "Get-CimInstance Win32_Printer | Select-Object -ExpandProperty Name"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AgentError(f"Could not list printers: {e}")
    return [line.strip() for line in out.splitlines() if line.strip()]


def resolve_printer(wanted: str, printers: list[str] | None = None) -> str:
    """Match a full or partial printer name ("6575", "C308", "canon") to an installed printer."""
    printers = printers if printers is not None else installed_printers()
    if not wanted:
        raise AgentError("No printer name given.")
    exact = [p for p in printers if p.lower() == wanted.lower()]
    if exact:
        return exact[0]
    partial = [p for p in printers if wanted.lower() in p.lower()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise AgentError(f'No installed printer matches "{wanted}". Installed: {", ".join(printers) or "none"}')
    raise AgentError(f'"{wanted}" matches several printers ({", ".join(partial)}). Use a longer name in config.ini.')


def find_sumatra(configured: str) -> str:
    candidates = [configured] if configured else []
    candidates += [
        os.path.join(HERE, "SumatraPDF.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "SumatraPDF", "SumatraPDF.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "SumatraPDF", "SumatraPDF.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "SumatraPDF", "SumatraPDF.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    found = shutil.which("SumatraPDF")
    if found:
        return found
    raise AgentError("SumatraPDF was not found. Install it from https://www.sumatrapdfreader.org "
                     "or set sumatra_path in config.ini.")


def word_to_pdf(src: str, dst: str) -> None:
    """Convert .doc/.docx to PDF with Microsoft Word (must be installed)."""
    ps = (
        "$ErrorActionPreference='Stop';"
        "$w=New-Object -ComObject Word.Application; $w.Visible=$false;"
        "try { $d=$w.Documents.Open($env:PF_SRC, $false, $true); $d.SaveAs2($env:PF_DST, 17); $d.Close($false) }"
        " finally { $w.Quit() }"
    )
    env = {**os.environ, "PF_SRC": src, "PF_DST": dst}
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                       timeout=180, env=env, creationflags=NO_WINDOW)
    if r.returncode != 0 or not os.path.isfile(dst):
        raise AgentError("Could not convert the Word file (is Microsoft Word installed?) "
                         + (r.stderr.strip().splitlines() or [""])[-1])


def print_file(path: str, printer: str, sumatra: str, *, copies: int = 1, duplex: bool = False,
               color: bool = False, paper: str = "", landscape: bool = False, pages: str = "") -> None:
    """Print one file silently. pages: "1-3,5" (empty = all)."""
    ext = path.rsplit(".", 1)[-1].lower()
    tmp_pdf = None
    if ext in ("doc", "docx"):
        tmp_pdf = path + ".pdf"
        word_to_pdf(path, tmp_pdf)
        path = tmp_pdf
    elif ext not in ("pdf", "jpg", "jpeg", "png"):
        raise AgentError(f"Can't print .{ext} files")

    settings = [f"{max(1, copies)}x", "color" if color else "monochrome", "fit"]
    if duplex:
        settings.append("duplexshort" if landscape else "duplexlong")
    else:
        settings.append("simplex")
    if landscape:
        settings.append("landscape")
    if paper and paper.upper() in ("A4", "A3", "A5", "LETTER", "LEGAL"):
        settings.append(f"paper={paper.upper()}")
    if pages:
        settings.insert(0, pages)
    cmd = [sumatra, "-print-to", printer, "-print-settings", ",".join(settings), "-silent", "-exit-when-done", path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, creationflags=NO_WINDOW)
    finally:
        if tmp_pdf and os.path.exists(tmp_pdf):
            os.remove(tmp_pdf)
    if r.returncode != 0:
        raise AgentError(f"SumatraPDF could not print (exit code {r.returncode}). {r.stderr.strip()}")


# ---------------------------------------------------------------------------
# Test page (a tiny hand-written PDF, no libraries needed)
# ---------------------------------------------------------------------------
def make_test_pdf(path: str, printer: str) -> None:
    def esc(t: str) -> str:
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    now = dt.datetime.now().strftime("%d %b %Y, %I:%M %p")
    lines = [
        "BT /F1 26 Tf 60 770 Td (PrintFlow test page) Tj ET",
        f"BT /F1 13 Tf 60 740 Td ({esc('Printer: ' + printer)}) Tj ET",
        f"BT /F1 13 Tf 60 720 Td ({esc('Printed: ' + now)}) Tj ET",
        "BT /F1 12 Tf 60 690 Td (If you can read this, the printer is connected and working.) Tj ET",
        # grey scale strip
        "0 g 60 600 70 60 re f", "0.25 g 135 600 70 60 re f", "0.5 g 210 600 70 60 re f",
        "0.75 g 285 600 70 60 re f", "0 G 1 w 360 600 70 60 re S",
        "0 g BT /F1 10 Tf 60 585 Td (Black - 25% - 50% - 75% - White) Tj ET",
        # colour strip (prints grey on a black-and-white printer)
        "1 0 0 0 k 60 480 70 60 re f", "0 1 0 0 k 135 480 70 60 re f", "0 0 1 0 k 210 480 70 60 re f",
        "1 0 0 0 rg 285 480 70 60 re f", "0 0.6 0 rg 360 480 70 60 re f", "0 0 1 rg 435 480 70 60 re f",
        "0 g BT /F1 10 Tf 60 465 Td (Cyan - Magenta - Yellow - Red - Green - Blue) Tj ET",
        # alignment frame and fine text
        "0 G 0.5 w 36 36 523 770 re S",
        "BT /F1 7 Tf 60 420 Td (Small text check: the quick brown fox jumps over the lazy dog 0123456789) Tj ET",
    ]
    stream = "\n".join(lines).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    with open(path, "wb") as f:
        f.write(out)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------
def api(cfg: dict, method: str, path: str, body: dict | None = None, timeout: int = 90):
    req = urllib.request.Request(
        cfg["backend_url"] + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Staff-Pin": cfg["staff_pin"], "Content-Type": "application/json", "User-Agent": "PrintFlow-PrintAgent/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail")
        except Exception:
            detail = e.reason
        if e.code in (401, 403, 429):
            raise SystemExit(f"Backend refused the staff PIN ({e.code}: {detail}). Fix staff_pin in config.ini, then restart.")
        raise AgentError(f"Backend error {e.code}: {detail}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise AgentError(f"Can't reach the backend ({getattr(e, 'reason', e)}). Retrying...")


def download(url: str, dest: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "PrintFlow-PrintAgent/1.0"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def split_page_range(spec: str, file_pages: list[int]) -> list[str]:
    """Turn an order-wide range like "1-3,14" into a range for each file ("" = skip that file)."""
    wanted: set[int] = set()
    for part in (spec or "").replace(" ", "").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        wanted.update(range(int(a), int(b or a) + 1))
    result, start = [], 0
    for n in file_pages:
        local = sorted(p - start for p in wanted if start < p <= start + n)
        start += n
        if not local:
            result.append("")
            continue
        runs, run_start, prev = [], local[0], local[0]
        for p in local[1:] + [None]:
            if p is not None and p == prev + 1:
                prev = p
                continue
            runs.append(f"{run_start}-{prev}" if prev != run_start else str(run_start))
            if p is not None:
                run_start = prev = p
        result.append(",".join(runs))
    return result


def print_job(cfg: dict, job: dict, printers: list[str], sumatra: str) -> str:
    color = (job.get("color_mode") or "").lower().startswith("col")
    wanted = cfg["color_printer"] if color and cfg["color_printer"] else cfg["bw_printer"] or cfg["color_printer"]
    printer = resolve_printer(wanted, printers)
    files = job["files"]
    if job.get("page_range_mode") == "custom" and all(f.get("pages") for f in files):
        ranges = split_page_range(job.get("page_range_spec") or "", [int(f["pages"]) for f in files])
    else:
        ranges = [""] * len(files)
    if (job.get("n_up_layout") or 1) > 1:
        log(f"  note: order asks for {job['n_up_layout']} pages per sheet; printing 1 per sheet (set N-up by hand if needed)")
    if (job.get("binding") or "NONE") != "NONE":
        log(f"  note: binding {job['binding']} to be done by hand")
    if job.get("instructions"):
        log(f"  customer note: {job['instructions']}")

    workdir = tempfile.mkdtemp(prefix="printflow_")
    try:
        for i, (f, pages) in enumerate(zip(files, ranges), 1):
            if job.get("page_range_mode") == "custom" and pages == "":
                continue
            local = os.path.join(workdir, f"{i:02d}.{f['ext']}")
            download(f["url"], local)
            log(f"  printing {f['name']} on {printer}" + (f" (pages {pages})" if pages else ""))
            print_file(local, printer, sumatra, copies=int(job.get("copies") or 1),
                       duplex=(job.get("sides") or "").lower().startswith("back"), color=color,
                       paper=job.get("paper_size") or "", landscape=job.get("orientation") == "landscape", pages=pages)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return printer


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def cmd_printers(_args) -> None:
    printers = installed_printers()
    print("Printers installed on this PC:")
    for p in printers:
        print("  -", p)
    if not printers:
        print("  (none) Add the Canon and Konica in Windows Settings > Bluetooth & devices > Printers & scanners.")


def cmd_test(args) -> None:
    cfg = load_config() if os.path.exists(CONFIG_PATH) else {"bw_printer": "", "color_printer": "", "sumatra_path": ""}
    sumatra = find_sumatra(cfg["sumatra_path"])
    printers = installed_printers()
    names = [args.printer] if args.printer else [n for n in (cfg["bw_printer"], cfg["color_printer"]) if n]
    if not names:
        raise AgentError("Say which printer: python print_agent.py test --printer canon")
    for wanted in names:
        printer = resolve_printer(wanted, printers)
        path = os.path.join(tempfile.gettempdir(), "printflow_test_page.pdf")
        make_test_pdf(path, printer)
        log(f"Printing test page on {printer} ...")
        print_file(path, printer, sumatra, color=True)
        log(f"Sent to {printer}. Check the printer tray.")


def cmd_print(args) -> None:
    cfg = load_config() if os.path.exists(CONFIG_PATH) else {"bw_printer": "", "color_printer": "", "sumatra_path": ""}
    if not os.path.isfile(args.file):
        raise AgentError(f"File not found: {args.file}")
    wanted = args.printer or (cfg["color_printer"] if args.color and cfg["color_printer"] else cfg["bw_printer"])
    printer = resolve_printer(wanted)
    log(f"Printing {args.file} on {printer} ...")
    print_file(os.path.abspath(args.file), printer, find_sumatra(cfg["sumatra_path"]), copies=args.copies,
               duplex=args.duplex, color=args.color, paper=args.paper, landscape=args.landscape, pages=args.pages)
    log("Sent.")


def cmd_run(_args) -> None:
    cfg = load_config()
    if not cfg["backend_url"] or not cfg["staff_pin"]:
        raise AgentError("Fill in backend_url and staff_pin in config.ini.")
    sumatra = find_sumatra(cfg["sumatra_path"])
    printers = installed_printers()
    for label in ("bw_printer", "color_printer"):
        if cfg[label]:
            log(f"{label.replace('_', ' ')}: {resolve_printer(cfg[label], printers)}")
    log(f"Watching {cfg['backend_url']} for new orders every {cfg['poll_seconds']}s. Press Ctrl+C to stop.")

    failed_at: dict[str, float] = {}
    while True:
        try:
            jobs = api(cfg, "GET", "/api/agent/queue").get("jobs", [])
            for job in jobs:
                oid = job["id"]
                if time.time() - failed_at.get(oid, 0) < RETRY_FAILED_AFTER:
                    continue
                try:
                    api(cfg, "POST", f"/api/agent/orders/{oid}/claim")
                except AgentError:
                    continue  # someone else took it
                log(f"Order {oid} ({job.get('customer_name')}, {job.get('color_mode')}, {job.get('copies')} copies)")
                try:
                    printer = print_job(cfg, job, printers, sumatra)
                    api(cfg, "POST", f"/api/agent/orders/{oid}/done", {"printer": printer})
                    log(f"Order {oid} printed on {printer}.")
                except Exception as e:  # keep running whatever happens to one order
                    failed_at[oid] = time.time()
                    log(f"Order {oid} FAILED: {e}. It stays in the queue; retrying in {RETRY_FAILED_AFTER // 60} min.")
                    try:
                        api(cfg, "POST", f"/api/agent/orders/{oid}/failed", {"error": str(e)[:300]})
                    except AgentError:
                        pass
        except AgentError as e:
            log(str(e))
        time.sleep(cfg["poll_seconds"])


def main() -> None:
    ap = argparse.ArgumentParser(description="PrintFlow print agent")
    sub = ap.add_subparsers(dest="command")
    sub.add_parser("printers", help="list installed printers")
    t = sub.add_parser("test", help="print a test page")
    t.add_argument("--printer", help='full or partial name, e.g. "6575" or "C308"')
    p = sub.add_parser("print", help="print a file directly")
    p.add_argument("file")
    p.add_argument("--printer", help='full or partial name, e.g. "6575" or "C308"')
    p.add_argument("--copies", type=int, default=1)
    p.add_argument("--duplex", action="store_true", help="print on both sides")
    p.add_argument("--color", action="store_true")
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--paper", default="", help="A4, A3, Legal ...")
    p.add_argument("--pages", default="", help='e.g. "1-3,5"')
    sub.add_parser("run", help="watch for orders and print them")
    args = ap.parse_args()
    handlers = {"printers": cmd_printers, "test": cmd_test, "print": cmd_print, "run": cmd_run, None: cmd_run}
    try:
        handlers[args.command](args)
    except AgentError as e:
        log(f"ERROR: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
