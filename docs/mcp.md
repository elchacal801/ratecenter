# Use from an AI agent (MCP)

`ratecenter mcp` serves the warehouse over the [Model Context Protocol](https://modelcontextprotocol.io), so an agent can ask it questions directly instead of driving the command line.

```bash
pip install 'ratecenter[mcp]'
ratecenter sync --prebuilt
```

Then point the agent's application at it. Most take this form:

```json
{
  "mcpServers": {
    "ratecenter": { "command": "ratecenter", "args": ["mcp"] }
  }
}
```

In Claude Code: `claude mcp add ratecenter -- ratecenter mcp`.

| Tool | Answers | Sends anything? |
|---|---|---|
| `lookup_numbers` | Who each number was assigned to, the company behind it, enforcement, complaints, both scores | No |
| `investigate_numbers` | What a list of up to 5,000 numbers has in common, and which carriers have an FCC record | No |
| `lookup_carrier` | A carrier by name, OCN, or FRN: registration, related companies, enforcement, numbers held | No |
| `database_status` | What is loaded and how old it is | No |
| `paid_lookup` | The carrier serving a number now, line type, caller name | **Yes**, to Telnyx or Twilio, for money |

The free tools have no way to go online: a prefix the warehouse does not hold is reported missing.

**Paid lookups are the operator's decision, not the agent's.** `paid_lookup` does not exist unless the server is started with it:

```json
"args": ["mcp", "--allow-paid", "--max-spend", "2.00"]
```

- `--max-spend` is a ceiling in dollars for as long as the server runs ($1.00 by default). The cost is reserved before anything is sent and is not handed back when a lookup fails, since a failure may still be billed. Restarting the server starts a new ceiling.
- The tool returns the price and who would receive the numbers unless it is called with `dry_run: false`, and its description tells the agent to get your agreement in between. It is marked as reaching outside, so most applications will also ask you themselves.
- Twilio's `line_status` and `sim_swap` have no published price and are left out here.
- Every number sent is in the answer's `disclosed_to`.

**A watchlist is shown one match at a time.** Start the server with `--watchlist known.csv` and an answer includes the entries for the numbers asked about and for their neighbours, never the whole list. It has to be named here: one set in `config.toml` is not used, because the agent's model may run somewhere else.

**What this does not change:** the agent reads every number it is given and every answer it gets. If its model runs in the cloud, so has its provider. For a subject whose number must not leave the machine, use a model that runs on it, or the command line.
