- **`ai` and `mcp-server/vmaf-mcp` extend the root ruff configuration** instead
  of repeating its line length ([`ai/pyproject.toml`](ai/pyproject.toml),
  [`mcp-server/vmaf-mcp/pyproject.toml`](mcp-server/vmaf-mcp/pyproject.toml));
  the four other Python packages keep ruff's default rule set, with the reason
  written next to their configuration, for example in
  [`tools/vmaf-tune/pyproject.toml`](tools/vmaf-tune/pyproject.toml).
