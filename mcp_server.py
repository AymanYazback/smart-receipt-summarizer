"""
Receipts MCP Server

Exposes the Smart Receipt Summarizer's SQLite database to AI assistants
(Claude Desktop, Claude Code, or any MCP client) as a set of read-only tools.

Run directly:      python mcp_server.py
Test interactively: npx @modelcontextprotocol/inspector python mcp_server.py   (needs Node.js)
"""

import os
import sqlite3

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

# Use an absolute path: MCP clients launch this script from their own working
# directory, so a relative "receipts.db" would point to the wrong place.
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "receipts.db")

mcp = MCPServer(
    "receipts",
    instructions="Read-only access to saved receipts and AI-estimated tax-deductibility flags.",
)

# Tells MCP clients these tools only read data, so they are safe to run without confirmation.
READ_ONLY = ToolAnnotations(read_only_hint=True)


def query(sql, params=()):
    """Run a read-only query and return rows as dictionaries."""
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(
            "No receipts database found. Run app.py and summarize a receipt first."
        )
    # mode=ro opens the database read-only, so no tool can modify or delete data.
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def date_filter(start_date, end_date, column="r.date"):
    """Build a WHERE clause for an optional date range (dates are YYYY-MM-DD)."""
    clauses, params = [], []
    if start_date:
        clauses.append(f"{column} >= ?")
        params.append(start_date)
    if end_date:
        clauses.append(f"{column} <= ?")
        params.append(end_date)
    return clauses, params


@mcp.tool(annotations=READ_ONLY)
def list_receipts(
    vendor: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """List saved receipts, newest first.

    Args:
        vendor: Optional text to match in the vendor name (case-insensitive).
        start_date: Optional earliest date, formatted YYYY-MM-DD.
        end_date: Optional latest date, formatted YYYY-MM-DD.
        limit: Maximum number of receipts to return (1-200).
    """
    clauses, params = date_filter(start_date, end_date)
    if vendor:
        clauses.append("r.vendor LIKE ?")
        params.append(f"%{vendor}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 200)))
    return query(
        f"""SELECT r.id, r.vendor, r.total, r.date,
                   COUNT(i.id) AS item_count,
                   COALESCE(SUM(CASE WHEN i.tax_deductible THEN i.amount END), 0) AS deductible_total
            FROM receipts r LEFT JOIN items i ON i.receipt_id = r.id
            {where}
            GROUP BY r.id
            ORDER BY r.date DESC, r.id DESC
            LIMIT ?""",
        params,
    )


@mcp.tool(annotations=READ_ONLY)
def get_receipt(receipt_id: int) -> dict:
    """Get one receipt with all of its line items.

    Args:
        receipt_id: The receipt's ID (from list_receipts).
    """
    receipts = query("SELECT id, vendor, total, date FROM receipts WHERE id = ?", (receipt_id,))
    if not receipts:
        return {"error": f"No receipt with ID {receipt_id}."}
    receipt = receipts[0]
    receipt["items"] = query(
        """SELECT name, amount, category, tax_deductible, deduction_category, reason
           FROM items WHERE receipt_id = ?""",
        (receipt_id,),
    )
    for item in receipt["items"]:
        item["tax_deductible"] = bool(item["tax_deductible"])
    return receipt


@mcp.tool(annotations=READ_ONLY)
def search_items(text: str, deductible_only: bool = False) -> list[dict]:
    """Search line items by name across all receipts.

    Args:
        text: Text to find in item names (case-insensitive), e.g. "camera".
        deductible_only: If true, return only items flagged as tax-deductible.
    """
    sql = """SELECT i.name, i.amount, i.category, i.tax_deductible, i.deduction_category,
                    r.id AS receipt_id, r.vendor, r.date
             FROM items i JOIN receipts r ON r.id = i.receipt_id
             WHERE i.name LIKE ?"""
    if deductible_only:
        sql += " AND i.tax_deductible"
    rows = query(sql + " ORDER BY r.date DESC LIMIT 100", (f"%{text}%",))
    for row in rows:
        row["tax_deductible"] = bool(row["tax_deductible"])
    return rows


@mcp.tool(annotations=READ_ONLY)
def spending_summary(
    group_by: str = "category",
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Summarize spending and tax-deductible totals, grouped for reporting.

    Args:
        group_by: One of "category", "vendor", or "deduction_category".
        start_date: Optional earliest date, formatted YYYY-MM-DD.
        end_date: Optional latest date, formatted YYYY-MM-DD.
    """
    # Only allow known column names: the group_by value is inserted into the SQL,
    # so it must never come straight from the caller.
    columns = {"category": "i.category", "vendor": "r.vendor",
               "deduction_category": "i.deduction_category"}
    if group_by not in columns:
        return {"error": f"group_by must be one of: {', '.join(columns)}"}
    column = columns[group_by]

    clauses, params = date_filter(start_date, end_date)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    groups = query(
        f"""SELECT COALESCE({column}, 'Uncategorized') AS name,
                   ROUND(SUM(i.amount), 2) AS spent,
                   ROUND(COALESCE(SUM(CASE WHEN i.tax_deductible THEN i.amount END), 0), 2) AS deductible,
                   COUNT(*) AS item_count
            FROM items i JOIN receipts r ON r.id = i.receipt_id
            {where}
            GROUP BY name
            ORDER BY spent DESC""",
        params,
    )
    return {
        "group_by": group_by,
        "total_spent": round(sum(g["spent"] for g in groups), 2),
        "total_deductible": round(sum(g["deductible"] for g in groups), 2),
        "groups": groups,
        "note": "Deductibility flags are AI-generated estimates, not tax advice.",
    }


if __name__ == "__main__":
    mcp.run()  # communicates over stdin/stdout, so never print() in this file
