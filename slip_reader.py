"""OfficeTalks delivery slip reader.

Reads a "WAREHOUSE PICKING & PACKING SLIP" PDF and returns structured order data.
Never guesses: if a required field is missing, it raises SlipParseError so the
caller can flag the slip for manual review.

Usage:
    python slip_reader.py path/to/slip.pdf
"""
import json
import re
import sys
from dataclasses import dataclass, field, asdict

import pdfplumber


class SlipParseError(Exception):
    pass


class OcrUnavailable(RuntimeError):
    """Tesseract is not installed on this machine (a setup problem, not a bad slip)."""


@dataclass
class Product:
    index: str
    model: str
    variants: list = field(default_factory=list)   # e.g. CURIOUS, MEDIUM BACK, BLACK
    quantity: int = 0
    customisation: dict = field(default_factory=dict)  # e.g. {"ARMREST": "ADJ ARMREST"}


@dataclass
class Slip:
    order_no: str          # "ODR-67"
    order_number: int      # 67
    date: str              # "23-11-2026"
    customer: str
    warehouse: str
    transport: str
    total_quantity: int
    products: list
    special_remarks: str
    customer_remark: str
    transport_remark: str


def _clean(v):
    v = (v or "").strip()
    return "" if v in ("-", "—") else v


def extract_text(path):
    with pdfplumber.open(path) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages)


HEADING_RE = re.compile(r"PICKING\s*&\s*PACKING\s*SLIP", re.I)


def ocr_lines(path, psm=4):
    """For PDFs whose text is drawn as shapes (no text layer): render each page and read it with
    Tesseract. Returns a list of lines, top to bottom; each line is a list of (left_x, word)."""
    try:
        import pypdfium2 as pdfium
        import pytesseract
        from pytesseract import Output
        pytesseract.get_tesseract_version()
    except Exception as e:
        raise OcrUnavailable(f"OCR is not available: {e}")
    lines = []
    for page in pdfium.PdfDocument(path):
        img = page.render(scale=3).to_pil().convert("L")
        d = pytesseract.image_to_data(img, config=f"--psm {psm}", output_type=Output.DICT)
        rows = {}                                   # tesseract line -> (top, [(left, word)])
        for i, w in enumerate(d["text"]):
            if w.strip() and float(d["conf"][i]) >= 0:
                key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
                top, words = rows.setdefault(key, (d["top"][i], []))
                words.append((d["left"][i], w.strip()))
                rows[key] = (min(top, d["top"][i]), words)
        for _, words in sorted(rows.values(), key=lambda r: r[0]):
            lines.append(sorted(words))
    return lines


def ocr_columns(lines):
    """Warehouse (left column) and Customer (right column) can each wrap onto two lines, so split
    them by horizontal position rather than by spaces."""
    for i, ln in enumerate(lines):
        words = [w for _, w in ln]
        if "Warehouse" in words and "Customer" in words:
            col = next(x for x, w in ln if w == "Customer") - 20
            left, right = [], []
            for nxt in lines[i + 1:]:
                if nxt[0][1].lower().startswith("transport"):
                    break
                for x, w in nxt:
                    (left if x < col else right).append(w)
            return {"warehouse": " ".join(left), "customer": " ".join(right)}
    return None


def parse_text(text, columns=None):
    if not HEADING_RE.search(text):
        raise SlipParseError("Not a picking & packing slip")

    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # --- Order no. + date (line after the "Order No. Date" header) ---
    m = re.search(r"\b[O0]DR\s*[-\u2013]\s*(\d+)\s+(\d{2})\s*[-\u2013/.]\s*(\d{2})\s*[-\u2013/.]\s*(\d{4})", text)
    if not m:
        raise SlipParseError("Order number / date not found")
    order_number = int(m.group(1))
    order_no = f"ODR-{order_number}"
    date = f"{m.group(2)}-{m.group(3)}-{m.group(4)}"

    # --- Warehouse + customer (line after "Warehouse Customer") ---
    warehouse = customer = ""
    if columns:                                  # OCR path: already split by column position
        warehouse, customer = _clean(columns["warehouse"]), _clean(columns["customer"])
    for i, l in enumerate(lines):
        if columns:
            break
        if l.startswith("Warehouse") and "Customer" in l and i + 1 < len(lines):
            row = lines[i + 1]
            parts = row.split(" ", 1)
            warehouse = _clean(parts[0])
            customer = _clean(parts[1]) if len(parts) > 1 else ""
            break
    if not customer:
        raise SlipParseError("Customer not found")

    # --- Transport ---
    transport = ""
    for i, l in enumerate(lines):
        if l.lower() == "transport" and i + 1 < len(lines):
            transport = _clean(lines[i + 1])
            break

    # --- Total quantity ---
    m = re.search(r"TOTAL QUANTITY:\s*(\d+)", text)
    if not m:
        raise SlipParseError("Total quantity not found")
    total_quantity = int(m.group(1))

    # --- Products: blocks starting "NN. Model Number: X" up to the remarks ---
    body_start = text.index("PRODUCT DETAILS") if "PRODUCT DETAILS" in text else 0
    rem_pos = text.find("SPECIAL REMARKS:")
    body = text[body_start: rem_pos if rem_pos != -1 else len(text)]

    blocks = re.split(r"(?m)^\s*(?=\d{2}\.\s+Model Number:)", body)
    products = []
    for blk in blocks:
        hm = re.match(r"\s*(\d{2})\.\s+Model Number:\s*(.+)", blk)
        if not hm:
            continue
        p = Product(index=hm.group(1), model=hm.group(2).strip())
        in_custom = False
        for l in blk.splitlines()[1:]:
            l = l.strip()
            if not l:
                continue
            qm = re.match(r"Quantity:\s*(\d+)", l)
            if qm:
                p.quantity = int(qm.group(1))
            elif l.startswith("CUSTOMISATION DETAILS"):
                in_custom = True
            elif in_custom and ":" in l:
                k, v = l.split(":", 1)
                p.customisation[k.strip()] = v.strip()
            elif not in_custom:
                p.variants.append(l)
        if p.quantity == 0:
            raise SlipParseError(f"Quantity missing for product {p.index}")
        products.append(p)

    if not products:
        raise SlipParseError("No products found")

    qty_sum = sum(p.quantity for p in products)
    if qty_sum != total_quantity:
        raise SlipParseError(
            f"Product quantities add to {qty_sum} but slip says {total_quantity}")

    # --- Remarks (multi-line safe: capture until the next label) ---
    def remark(label, next_label):
        pat = rf"{label}:\s*(.*?)\s*(?={next_label}:|\Z)" if next_label else rf"{label}:\s*(.*)\Z"
        mm = re.search(pat, text, re.S)
        return _clean(" ".join(mm.group(1).split())) if mm else ""

    return Slip(
        order_no=order_no, order_number=order_number, date=date,
        customer=customer, warehouse=warehouse, transport=transport,
        total_quantity=total_quantity, products=products,
        special_remarks=remark("SPECIAL REMARKS", "CUSTOMER REMARK"),
        customer_remark=remark("CUSTOMER REMARK", "TRANSPORT REMARK"),
        transport_remark=remark("TRANSPORT REMARK", None),
    )


def read_slip(path):
    text = extract_text(path)
    if len(text.strip()) >= 20:                  # normal PDF with a text layer
        return parse_text(text)
    last = None                                  # no text layer: read the page as an image
    for psm in (4, 6):                           # two OCR layout modes; the second is a fallback
        lines = ocr_lines(path, psm)
        if not lines:
            continue
        try:
            return parse_text("\n".join(" ".join(w for _, w in ln) for ln in lines),
                              columns=ocr_columns(lines))
        except SlipParseError as e:
            last = e
    raise last or SlipParseError("No text found in this PDF")


def slip_filename(slip, style="existing"):
    """Build the file name.

    style="existing": MF-23.11.2026-ORD-67.pdf  (your team's current pattern:
                      initials of each company word, date, order number)
    style="short":    M-23Nov-67.pdf
    """
    words = re.findall(r"[A-Za-z0-9]+", slip.customer)
    if style == "short":
        dd, mm, yyyy = slip.date.split("-")
        mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug",
               "Sep", "Oct", "Nov", "Dec"][int(mm) - 1]
        return f"{words[0][0].upper()}-{dd}{mon}-{slip.order_number}.pdf"
    initials = "".join(w[0].upper() for w in words)
    return f"{initials}-{slip.date.replace('-', '.')}-ORD-{slip.order_number}.pdf"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python slip_reader.py slip.pdf")
    try:
        s = read_slip(sys.argv[1])
    except SlipParseError as e:
        sys.exit(f"NEEDS REVIEW: {e}")
    print(json.dumps(asdict(s), indent=2))
    print("filename:", slip_filename(s))
    print("short   :", slip_filename(s, "short"))
