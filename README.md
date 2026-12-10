# Smart Receipt Summarizer

A Python desktop app that reads receipt images with Claude's vision API, extracts the vendor, date, total, and line items, and flags which items are likely tax-deductible for a given business type. Results are validated, saved to SQLite, and can be exported to CSV.

It also includes an **MCP server** that lets AI assistants such as Claude Desktop query the receipt database in plain English, for example: *"How much did I spend on equipment, and how much of it is deductible?"*

![App screenshot](screenshots/app.png)

## Why I built it

Sorting receipts for taxes by hand is slow and easy to get wrong. I wanted a tool that reads a receipt photo, structures the data, and explains which purchases are likely deductible for the owner's type of business.

## Features

- **Receipt reading with AI vision:** sends the image directly to Claude, which reads it and returns structured JSON in one step
- **Validation and error handling:** checks required fields, converts prices like `"$1,234.50"` to numbers, skips unreadable items, and warns when line items don't add up to the total
- **Batch processing:** upload several receipts at once; one bad file doesn't stop the rest
- **SQLite storage:** two related tables (receipts and items) linked by a foreign key
- **CSV export** for spreadsheets or an accountant
- **MCP server** with four read-only tools for AI assistants

## Tech stack

Python · Claude API (vision) · Model Context Protocol (MCP) · SQLite · Tkinter

## Architecture

```
app.py         → reads receipt images with Claude → validates → saves to receipts.db
mcp_server.py  → read-only tools over receipts.db → Claude Desktop (or any MCP client)
```

The GUI writes the data, and the MCP server lets an AI assistant read it.

## Setup

Requires Python 3.11+ and an [Anthropic API key](https://console.anthropic.com).

```
git clone https://github.com/AymanYazback/smart-receipt-summarizer.git
cd smart-receipt-summarizer
python -m venv .venv
.venv\Scripts\activate          # Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and add your API key:

```
ANTHROPIC_API_KEY=your-key-here
```

## Usage

### Desktop app

```
python app.py
```

Enter a business name and type (for example, "Photography"), upload one or more receipt images, and click **Summarize**. A sample receipt is included in `sample_receipts/`.

### MCP server (Claude Desktop)

In Claude Desktop, open **Settings → Developer → Edit Config** and add the server, using the full paths on your computer:

```json
{
  "mcpServers": {
    "receipts": {
      "command": "C:\\path\\to\\smart-receipt-summarizer\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\smart-receipt-summarizer\\mcp_server.py"]
    }
  }
}
```

Restart Claude Desktop, then ask questions about your receipts.

| Tool | What it does |
|------|--------------|
| `list_receipts` | Lists receipts, filtered by vendor or date range |
| `get_receipt` | Returns one receipt with all its line items |
| `search_items` | Finds items by name, optionally only deductible ones |
| `spending_summary` | Totals spending and deductible amounts by category, vendor, or deduction type |

**Security:** the server opens the database in read-only mode, marks every tool as read-only, and uses parameterized SQL queries.

## Project history

The first version used Google Cloud Vision for OCR and OpenAI for analysis. I migrated it to Claude's multimodal API, which combined the two steps into one call, removed two external services, and moved credentials out of the code into environment variables.

## Disclaimer

Deductibility flags are AI-generated estimates, not tax advice. Check with a tax professional before filing.
