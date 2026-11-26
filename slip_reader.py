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


def parse_text(text):
    if "PICKING & PACKING SLIP" not in text:
        raise SlipParseError("Not a picking & packing slip")

    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # --- Order no. + date (line after the "Order No. Date" header) ---
    m = re.search(r"(ODR-(\d+))\s+(\d{2}-\d{2}-\d{4})", text)
    if not m:
        raise SlipParseError("Order number / date not found")
    order_no, order_number, date = m.group(1), int(m.group(2)), m.group(3)

    # --- Warehouse + customer (line after "Warehouse Customer") ---
    warehouse = customer = ""
    for i, l in enumerate(lines):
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
        if l == "Transport" and i + 1 < len(lines):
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
        pat = rf"{label}:\s*(.*?)(?=\n{next_label}|\Z)" if next_label else rf"{label}:\s*(.*)\Z"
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
    return parse_text(extract_text(path))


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
