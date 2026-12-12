# Claude

Docker workspace that installs Claude Code at startup and configures Playwright, Hoppscotch, and Linear MCP servers. It includes a persistent `/home/coder` and a Docker-in-Docker sidecar.

To supply a Claude Code OAuth token at template publish time, use the sensitive `claude_code_oauth_token` variable.
