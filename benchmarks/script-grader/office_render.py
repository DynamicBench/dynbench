"""render/v1: office files an agent delivered (or an expert's reference files) as plain text for graders and judges.

Input  /input/task.json  {"payload": {"mode": "render", "files": {"<name>": "<base64>", ...}}}
Output /output/result.json {"texts": {"<name>": {"text": str, "format": str, "truncated": bool} |
                                                {"error": str}}, "error": null}

docx: paragraphs and tables (cells joined by " | ") in body order; xlsx: every sheet in workbook order, one line per
row as ``A1=value`` cells (formulas as ``=formula -> value``); pptx: text per slide in presentation order; pdf: the
text layer per page (pypdf; a scan without one renders as empty pages); text formats (txt, md, csv, tsv, json, html,
xml) as UTF-8. Anything else (images, encrypted PDFs) is an error for that file, never guessed at. The files are untrusted: parsing runs in a child as uid 52006 with memory and time limits, and zip
members are size-checked before they are read.
"""
import base64
import io
import json
import os
import posixpath
import re
import resource
import signal
import sys
import zipfile
import xml.etree.ElementTree as ET

UID = 52006
MAX_MEMBER = 64 << 20      # bytes of one uncompressed zip member
MAX_TOTAL = 256 << 20      # bytes of all members read from one file
MAX_CHARS = 200_000        # characters of text kept per file
MAX_PAGES = 500            # pages of one PDF
TEXT = {"txt", "md", "csv", "tsv", "json", "html", "htm", "xml", "yaml", "yml"}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class Package:
    def __init__(self, data: bytes):
        self.zip, self.read_total = zipfile.ZipFile(io.BytesIO(data)), 0

    def xml(self, name: str):
        info = self.zip.getinfo(name)
        self.read_total += info.file_size
        if info.file_size > MAX_MEMBER or self.read_total > MAX_TOTAL:
            raise ValueError(f"{name}: too large to render")
        return ET.fromstring(self.zip.read(info))

    def has(self, name: str) -> bool:
        return name in self.zip.namelist()

    def rels(self, part: str) -> dict:
        folder, base = posixpath.split(part)
        name = posixpath.join(folder, "_rels", base + ".rels")
        if not self.has(name):
            return {}
        return {r.get("Id"): posixpath.normpath(posixpath.join(folder, r.get("Target")))
                for r in self.xml(name).iter(REL + "Relationship")}


def _docx(pkg: Package) -> str:
    lines = []
    body = pkg.xml("word/document.xml").find(W + "body")
    for block in body:
        if block.tag == W + "p":
            lines.append("".join(t.text or "" for t in block.iter(W + "t")))
        elif block.tag == W + "tbl":
            for row in block.iter(W + "tr"):
                cells = ["".join(t.text or "" for t in cell.iter(W + "t")) for cell in row.iter(W + "tc")]
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def _xlsx(pkg: Package) -> str:
    shared = []
    if pkg.has("xl/sharedStrings.xml"):
        shared = ["".join(t.text or "" for t in si.iter(S + "t")) for si in pkg.xml("xl/sharedStrings.xml").iter(S + "si")]
    rels = pkg.rels("xl/workbook.xml")
    lines = []
    for sheet in pkg.xml("xl/workbook.xml").iter(S + "sheet"):
        lines.append(f"## sheet {sheet.get('name')}")
        for row in pkg.xml(rels[sheet.get(R + "id")]).iter(S + "row"):
            cells = []
            for cell in row.iter(S + "c"):
                kind, value = cell.get("t"), cell.find(S + "v")
                text = value.text if value is not None else ""
                if kind == "s" and text:
                    text = shared[int(text)]
                elif kind == "inlineStr":
                    text = "".join(t.text or "" for t in cell.iter(S + "t"))
                formula = cell.find(S + "f")
                if formula is not None and formula.text:
                    text = f"={formula.text} -> {text}"
                if text != "":
                    cells.append(f"{cell.get('r')}={text}")
            if cells:
                lines.append("\t".join(cells))
    return "\n".join(lines)


def _pptx(pkg: Package) -> str:
    rels = pkg.rels("ppt/presentation.xml")
    lines = []
    for number, slide in enumerate(pkg.xml("ppt/presentation.xml").iter(P + "sldId"), 1):
        lines.append(f"## slide {number}")
        for paragraph in pkg.xml(rels[slide.get(R + "id")]).iter(A + "p"):
            text = "".join(t.text or "" for t in paragraph.iter(A + "t"))
            if text.strip():
                lines.append(text)
    return "\n".join(lines)


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("encrypted PDF")
        if len(reader.pages) > MAX_PAGES:
            raise ValueError(f"{len(reader.pages)} pages (at most {MAX_PAGES})")
        return "\n".join(f"## page {number}\n{page.extract_text() or ''}" for number, page in enumerate(reader.pages, 1))
    except PyPdfError as error:
        raise ValueError(f"unreadable PDF: {error}") from error


def render(name: str, data: bytes) -> dict:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in TEXT:
        text, fmt = data.decode("utf-8", "replace"), ext
    elif ext in ("docx", "xlsx", "pptx"):
        text, fmt = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}[ext](Package(data)), ext
    elif ext == "pdf":
        text, fmt = _pdf(data), "pdf"
    else:
        return {"error": f"{ext or 'no extension'}: not a format this renderer reads"}
    text = re.sub(r"\n{3,}", "\n\n", text)
    return {"text": text[:MAX_CHARS], "format": fmt, "truncated": len(text) > MAX_CHARS}


def child(files: dict) -> dict:
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
    out = {}
    for name, encoded in files.items():
        try:
            out[name] = render(name, base64.b64decode(encoded))
        except (ValueError, KeyError, IndexError, zipfile.BadZipFile, ET.ParseError, MemoryError) as error:
            out[name] = {"error": f"{type(error).__name__}: {str(error)[:200]}"}
    return out


def main():
    with open("/input/task.json") as stream:
        files = json.load(stream)["payload"]["files"]
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        signal.alarm(120)
        texts = child(files)
        with os.fdopen(write_fd, "w") as stream:
            json.dump(texts, stream)
        os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd) as stream:
        raw = stream.read()
    os.waitpid(pid, 0)
    result = {"texts": json.loads(raw), "error": None} if raw else {"texts": {}, "error": "renderer died"}
    with open("/output/result.json", "w") as stream:
        json.dump(result, stream)


if __name__ == "__main__":
    sys.exit(main())
