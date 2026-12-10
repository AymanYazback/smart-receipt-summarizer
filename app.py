"""
Smart Receipt Summarizer

Reads receipt images with Claude's vision API, extracts structured data,
flags likely tax-deductible items, and stores results in SQLite.
Results are informational only and are not tax advice.
"""

import os
import json
import csv
import base64
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

import anthropic
from dotenv import load_dotenv

load_dotenv()  # loads ANTHROPIC_API_KEY from .env
client = anthropic.Anthropic()

MODEL = "claude-haiku-5-5"  # check docs.claude.com for current model names
DB_PATH = "receipts.db"
EXPORT_PATH = "receipts_export.csv"
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # keep images under ~5 MB

MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


class ReceiptError(Exception):
    """Raised when a receipt can't be read, parsed, or validated."""


# === Claude ===

def build_prompt(business_name, business_type):
    return f"""
You are a tax assistant for a business owner reviewing receipts.

Business Name: {business_name}
Business Type: {business_type}

Your task:
Analyze the receipt in the attached image and return the result in raw JSON format only.
Do NOT include any explanation, comments, or text outside the JSON.

JSON should include:
- vendor (string)
- total (number)
- date (string, formatted YYYY-MM-DD) 
- items (list of objects with: name, amount (number), category, tax_deductible (true/false), deduction_category, reason)

Rules:
- Only mark items as tax_deductible if they clearly qualify under U.S. tax rules for this business type.
- Do not guess if unsure; return false.
- Grocery and personal items are typically NOT deductible.
- If part of the receipt is unreadable, skip that item rather than inventing values.
- Be concise and structured.
"""


def analyze_receipt(image_path, business_name, business_type):
    """Send a receipt image to Claude and return its raw text reply."""
    ext = os.path.splitext(image_path)[1].lower()
    media_type = MEDIA_TYPES.get(ext)
    if media_type is None:
        raise ReceiptError(f"Unsupported file type '{ext}'. Use JPG, PNG, WEBP, or GIF.")
    if os.path.getsize(image_path) > MAX_IMAGE_BYTES:
        raise ReceiptError("Image is larger than 5 MB. Try a smaller photo or a screenshot.")

    with open(image_path, "rb") as f:
        image_data = base64.standard_b64encode(f.read()).decode("utf-8")

    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=2000,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image",
                     "source": {"type": "base64", "media_type": media_type, "data": image_data}},
                    {"type": "text", "text": build_prompt(business_name, business_type)},
                ],
            }],
        )
    except anthropic.APIError as e:
        raise ReceiptError(f"API error: {e}") from e

    # The reply can contain several blocks (e.g. a "thinking" block before the answer),
    # so collect only the text blocks instead of assuming the first block is text.
    text = "".join(block.text for block in response.content if block.type == "text")
    if not text:
        raise ReceiptError("Claude's reply contained no text.")
    return text


# === Parsing & validation ===

def parse_json(raw):
    """Extract the JSON object from Claude's reply, even if it's wrapped in ``` fences."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise ReceiptError("Claude's reply didn't contain any JSON.")
    try:
        return json.loads(raw[start:end + 1])
    except json.JSONDecodeError as e:
        raise ReceiptError(f"Claude's reply wasn't valid JSON ({e.msg}).") from e


def to_number(value, field):
    """Convert numbers or strings like '$1,234.50' to float."""
    if isinstance(value, bool):  # bool is a subclass of int, so reject it explicitly
        raise ReceiptError(f"'{field}' is not a number: {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace("$", "").replace(",", "").strip())
        except ValueError:
            pass
    raise ReceiptError(f"'{field}' is not a number: {value!r}")


def validate_receipt(data):
    """Check required fields and types. Returns (clean_data, warnings).

    Fatal problems raise ReceiptError; fixable ones become warnings.
    """
    if not isinstance(data, dict):
        raise ReceiptError("Expected a JSON object.")
    missing = [k for k in ("vendor", "total", "date", "items") if k not in data]
    if missing:
        raise ReceiptError(f"Missing fields: {', '.join(missing)}")
    if not isinstance(data["items"], list) or not data["items"]:
        raise ReceiptError("No items found on the receipt.")

    warnings = []
    clean = {
        "vendor": str(data["vendor"] or "Unknown vendor"),
        "date": str(data["date"] or "Unknown date"),
        "total": to_number(data["total"], "total"),
        "items": [],
    }

    for i, item in enumerate(data["items"], start=1):
        if not isinstance(item, dict) or "amount" not in item:
            warnings.append(f"Skipped item {i}: missing amount.")
            continue
        try:
            amount = to_number(item["amount"], f"item {i} amount")
        except ReceiptError as e:
            warnings.append(f"Skipped item {i}: {e}")
            continue

        deductible = item.get("tax_deductible")
        if not isinstance(deductible, bool):
            warnings.append(f"Item {i}: deductibility unclear, marked not deductible.")
            deductible = False  # same rule as the prompt: when unsure, not deductible

        clean["items"].append({
            "name": str(item.get("name") or f"Item {i}"),
            "amount": amount,
            "category": item.get("category") or "Uncategorized",
            "tax_deductible": deductible,
            "deduction_category": item.get("deduction_category"),
            "reason": item.get("reason") or "No explanation provided",
        })

    if not clean["items"]:
        raise ReceiptError("No valid items could be read.")

    # Tax and tips mean items rarely sum exactly to the total, so allow some slack.
    items_sum = sum(item["amount"] for item in clean["items"])
    tolerance = max(1.00, clean["total"] * 0.15)
    if abs(items_sum - clean["total"]) > tolerance:
        warnings.append(
            f"Items add up to ${items_sum:.2f} but the total is ${clean['total']:.2f}. "
            "Double-check this receipt."
        )

    return clean, warnings


def process_receipt(image_path, business_name, business_type):
    """Full pipeline: image -> Claude -> JSON -> validated data."""
    raw = analyze_receipt(image_path, business_name, business_type)
    data = parse_json(raw)
    return validate_receipt(data)


# === Database ===

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''CREATE TABLE IF NOT EXISTS receipts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vendor TEXT, total REAL, date TEXT)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        receipt_id INTEGER, name TEXT, amount REAL,
        category TEXT, tax_deductible BOOLEAN,
        deduction_category TEXT, reason TEXT,
        FOREIGN KEY(receipt_id) REFERENCES receipts(id))''')
    conn.commit()
    conn.close()


def save_to_db(receipt):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('INSERT INTO receipts (vendor, total, date) VALUES (?, ?, ?)',
                   (receipt['vendor'], receipt['total'], receipt['date']))
    receipt_id = cursor.lastrowid
    for item in receipt['items']:
        cursor.execute('''INSERT INTO items
            (receipt_id, name, amount, category, tax_deductible, deduction_category, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)''',
                       (receipt_id, item['name'], item['amount'], item['category'],
                        int(item['tax_deductible']), item['deduction_category'], item['reason']))
    conn.commit()
    conn.close()


def fetch_all_receipts():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('SELECT id, vendor, total, date FROM receipts')
    receipts = cursor.fetchall()
    conn.close()
    return receipts


def fetch_items_for_receipt(receipt_id):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''SELECT name, amount, category, tax_deductible, deduction_category, reason
                      FROM items WHERE receipt_id = ?''', (receipt_id,))
    items = cursor.fetchall()
    conn.close()
    return items


def export_to_csv():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''SELECT r.id, r.vendor, r.total, r.date, i.name, i.amount, i.category,
                      i.tax_deductible, i.deduction_category, i.reason
                      FROM receipts r
                      JOIN items i ON r.id = i.receipt_id''')
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        messagebox.showinfo("No Data", "There are no saved receipts to export.")
        return

    with open(EXPORT_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Receipt ID", "Vendor", "Total", "Date", "Item Name", "Amount", "Category",
                         "Tax Deductible?", "Deduction Category", "Reason"])
        writer.writerows(rows)
    messagebox.showinfo("Exported", f"Receipts exported to {EXPORT_PATH}")


# === Display ===

def format_receipt(receipt, warnings):
    deductible_total = sum(i['amount'] for i in receipt['items'] if i['tax_deductible'])
    lines = [
        f"🧾 Vendor: {receipt['vendor']}",
        f"🗓️ Date: {receipt['date']}",
        f"💵 Total: ${receipt['total']:.2f}",
        f"📊 Deductible Total: ${deductible_total:.2f}",
        "",
        "Items:",
    ]
    for item in receipt['items']:
        status = "✅" if item['tax_deductible'] else "❌"
        lines.append(f"• {item['name']} - ${item['amount']:.2f} [{status} {item['reason']}]")
    for w in warnings:
        lines.append(f"⚠️ {w}")
    return "\n".join(lines)


# === GUI ===

class ReceiptApp:
    def __init__(self, root):
        self.root = root
        self.file_paths = []

        root.title("Smart Receipt Summarizer")
        root.geometry("800x800")

        tk.Label(root, text="Business Name:").pack()
        self.business_name_entry = tk.Entry(root, width=50)
        self.business_name_entry.pack()

        tk.Label(root, text="Business Type (e.g., Photography, Freelance Writing):").pack()
        self.business_type_entry = tk.Entry(root, width=50)
        self.business_type_entry.pack()

        tk.Button(root, text="📤 Upload Receipt(s)", command=self.upload_files).pack(pady=5)
        tk.Button(root, text="🧠 Summarize", command=self.run_summary).pack(pady=5)
        tk.Button(root, text="📄 Export to CSV", command=export_to_csv).pack(pady=5)
        tk.Button(root, text="🗂 View Saved Receipts", command=self.view_saved_receipts).pack(pady=5)

        self.status_label = tk.Label(root, text="No files selected")
        self.status_label.pack(pady=5)

        self.result_box = scrolledtext.ScrolledText(root, width=90, height=25)
        self.result_box.pack(padx=10, pady=10)

        tk.Label(root, text="Deductibility flags are AI-generated estimates, not tax advice.",
                 fg="gray").pack(pady=(0, 5))

    def upload_files(self):
        self.file_paths = filedialog.askopenfilenames(
            title="Select one or more receipt images",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.webp *.gif")],
        )
        if self.file_paths:
            self.status_label.config(text=f"{len(self.file_paths)} file(s) selected")

    def run_summary(self):
        business_name = self.business_name_entry.get().strip()
        business_type = self.business_type_entry.get().strip()
        if not self.file_paths:
            messagebox.showerror("Error", "Please upload receipt(s) first.")
            return
        if not business_name or not business_type:
            messagebox.showerror("Missing Info", "Enter business name and type.")
            return

        self.result_box.delete(1.0, tk.END)
        total_files = len(self.file_paths)
        saved = 0

        for n, path in enumerate(self.file_paths, start=1):
            name = os.path.basename(path)
            self.status_label.config(text=f"Processing {n} of {total_files}: {name}")
            self.root.update_idletasks()  # refresh the label while we wait on the API

            try:
                receipt, warnings = process_receipt(path, business_name, business_type)
                save_to_db(receipt)
                saved += 1
                output = format_receipt(receipt, warnings)
            except ReceiptError as e:
                output = f"❗ Could not process {name}: {e}"
            except Exception as e:  # unexpected bug: show it instead of crashing the app
                output = f"❗ Unexpected error on {name}: {type(e).__name__}: {e}"

            self.result_box.insert(tk.END, output + "\n" + ("=" * 60) + "\n")

        self.status_label.config(text=f"Done: {saved} of {total_files} receipt(s) saved")

    def view_saved_receipts(self):
        receipts = fetch_all_receipts()
        if not receipts:
            messagebox.showinfo("No Data", "No receipts found in database.")
            return

        view_window = tk.Toplevel(self.root)
        view_window.title("Saved Receipts")

        dropdown = ttk.Combobox(view_window, width=80, state="readonly")
        dropdown.pack(pady=5)
        dropdown['values'] = [f"{r[0]} - {r[1]} - ${r[2]:.2f} on {r[3]}" for r in receipts]

        receipt_text = scrolledtext.ScrolledText(view_window, width=80, height=25)
        receipt_text.pack(padx=10, pady=10)

        def load_items(event):
            receipt_id = int(dropdown.get().split(" - ")[0])
            receipt_text.delete(1.0, tk.END)
            for name, amount, _category, deductible, _ded_cat, reason in fetch_items_for_receipt(receipt_id):
                status = "✅" if deductible else "❌"
                receipt_text.insert(tk.END, f"• {name} - ${amount:.2f} [{status} {reason or ''}]\n")

        dropdown.bind("<<ComboboxSelected>>", load_items)


def main():
    init_db()
    root = tk.Tk()
    ReceiptApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
