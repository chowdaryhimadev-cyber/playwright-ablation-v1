"""Render reports with the same installed Node Playwright browser as execution."""
from pathlib import Path
from engine.managed_process import run_managed

async def generate_pdf_report(html_path: str, output_pdf_path: str) -> bool:
    html_file = Path(html_path).resolve()
    pdf_file = Path(output_pdf_path).resolve()
    if not html_file.is_file():
        raise FileNotFoundError("Execution report HTML is missing")
    renderer = Path(__file__).with_name("render_report.cjs")
    if not renderer.is_file():
        import logging
        logging.getLogger(__name__).warning("PDF renderer missing (%s); skipping PDF generation.", renderer)
        return False
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    code, (stdout, stderr) = await run_managed(
        ["node", str(renderer), str(html_file), str(pdf_file)],
        cwd=str(renderer.parent.parent), timeout=60)
    if code != 0:
        raise RuntimeError("Report rendering failed: " + stderr.decode("utf-8", errors="replace")[:2000])
    if not pdf_file.is_file() or not pdf_file.read_bytes().startswith(b"%PDF-"):
        raise RuntimeError("Report renderer did not produce a PDF")
    return True
