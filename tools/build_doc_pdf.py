#!/usr/bin/env python3
"""把 docs/judge-评测说明.md 渲染成 PDF（HTML 中间产物同目录）。

    <cua venv>/bin/python tools/build_doc_pdf.py

依赖：markdown、playwright（含 chromium）。中文字体用系统自带的苹方。
"""
import re, sys, datetime
from pathlib import Path
import markdown
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
MD = ROOT / "docs/judge-评测说明.md"
HTML = ROOT / "docs/judge-评测说明.html"
PDF = ROOT / "docs/judge-评测说明.pdf"

CSS = """
@page { size: A4; margin: 18mm 16mm 18mm 16mm; }
html { -webkit-print-color-adjust: exact; }
body { font-family: "PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Microsoft YaHei",sans-serif;
       font-size: 10.5pt; line-height: 1.75; color: #1F2937; max-width: 100%; }
h1 { font-size: 26pt; margin: 0 0 6pt; }
h2 { font-size: 17pt; margin: 0 0 10pt; padding-bottom: 6pt; border-bottom: 2px solid #2F6FDB; color: #1F2937; page-break-before: always; page-break-after: avoid; }
h3 { font-size: 13pt; margin: 18pt 0 6pt; color: #2F6FDB; page-break-after: avoid; }
p { margin: 0 0 8pt; text-align: justify; }
strong { font-weight: 600; }
ul, ol { margin: 0 0 8pt; padding-left: 1.6em; }
li { margin: 0 0 3pt; }
li > ul { margin-top: 3pt; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 12pt; font-size: 9pt; line-height: 1.5; page-break-inside: auto; }
tr { page-break-inside: avoid; }
th, td { border: 1px solid #D1D5DB; padding: 4pt 6pt; vertical-align: top; text-align: left; }
th { background: #EEF3FB; font-weight: 600; }
td:first-child { white-space: nowrap; }
table.wide td:first-child { white-space: normal; }
code { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 0.9em; background: #F3F4F6; padding: 0 3px; border-radius: 3px; }
pre { background: #F7F8FA; border: 1px solid #E5E7EB; border-radius: 6px; padding: 8pt 10pt; font-size: 8.5pt; line-height: 1.5; white-space: pre-wrap; word-break: break-all; page-break-inside: avoid; }
pre code { background: none; padding: 0; font-size: inherit; }
figure { margin: 10pt 0 14pt; text-align: center; page-break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
figure.fullpage { page-break-before: always; margin: 0; }
figure.fullpage img { max-width: 100%; max-height: 238mm; }
figcaption { font-size: 9pt; color: #6B7280; margin-top: 4pt; }
hr { border: 0; border-top: 1px solid #E5E7EB; margin: 14pt 0; }
blockquote { border-left: 3px solid #D1D5DB; margin: 0 0 8pt; padding: 2pt 10pt; color: #4B5563; }
.cover { height: 240mm; display: flex; flex-direction: column; justify-content: center; page-break-after: always; }
.cover h1 { font-size: 34pt; border: 0; margin-bottom: 14pt; }
.cover .sub { font-size: 14pt; color: #4B5563; margin-bottom: 40pt; }
.cover .meta { font-size: 10.5pt; color: #6B7280; }
.toc { page-break-after: always; }
.toc h2 { page-break-before: auto; }
.toc ul { list-style: none; padding-left: 0; }
.toc ul ul { padding-left: 1.4em; }
.toc li { margin: 0 0 4pt; }
.toc a { color: #1F2937; text-decoration: none; }
"""

def main() -> int:
    md = MD.read_text(encoding="utf-8")
    # 去掉正文第一行的 H1，封面单独做
    title = "Judge 评测说明"
    md = re.sub(r"^# .*\n", "", md, count=1)
    html_body = markdown.markdown(md, extensions=["tables", "fenced_code", "toc", "sane_lists", "md_in_html"],
                                  extension_configs={"toc": {"toc_depth": "2-3"}})
    toc = markdown.Markdown(extensions=["toc"], extension_configs={"toc": {"toc_depth": "2-3"}})
    toc.convert(md); toc_html = toc.toc
    today = datetime.date.today().strftime("%Y 年 %m 月 %d 日")
    cover = f'''<div class="cover"><h1>{title}</h1>
<div class="sub">语音客服 Agent 的 LLM-as-a-Judge：方法、体系与当前做法</div>
<div class="meta">{today}</div></div>
<div class="toc"><h2>目录</h2>{toc_html}</div>'''
    doc = f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title><style>{CSS}</style></head><body>{cover}{html_body}</body></html>'
    HTML.write_text(doc, encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto(HTML.as_uri(), wait_until="networkidle")
        pg.pdf(path=str(PDF), format="A4", print_background=True, prefer_css_page_size=True,
               display_header_footer=True,
               header_template='<div></div>',
               footer_template='<div style="font-size:8pt;color:#9CA3AF;width:100%;text-align:center;font-family:PingFang SC,sans-serif;">'
                               '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')
        b.close()
    print(PDF, PDF.stat().st_size)
    return 0

if __name__ == "__main__":
    sys.exit(main())
