variable "claude_code_oauth_token" {
  description = "OAuth token passed to Claude Code via the CLAUDE_CODE_OAUTH_TOKEN env var. Generate one with `claude setup-token`."
  type        = string
  default     = ""
  sensitive   = true
}

module "claude-code" {
  count                   = data.coder_workspace.me.start_count
  source                  = "registry.coder.com/coder/claude-code/coder"
  version                 = "5.5.2"
  agent_id                = coder_agent.main.id
  claude_binary_path      = "$HOME/.local/bin"
  claude_code_version     = "latest"
  disable_autoupdater     = false
  enable_ai_gateway       = false
  icon                    = "/icon/claude.svg"
  install_claude_code     = true

  claude_code_oauth_token = var.claude_code_oauth_token

  model                   = ""
  post_install_script     = null
  pre_install_script      = null
  workdir                 = null

  mcp = <<-EOT
    {
      "mcpServers": {
        "playwright": {
          "command": "/bin/bash",
          "args": [
            "-lc",
            "exec mise x node@22 -- npx --yes @playwright/mcp@latest --headless --browser chromium --isolated --executable-path \"$(find /ms-playwright -type f -name chrome -print -quit)\""
          ]
        },
        "hoppscotch": {
          "command": "/usr/local/bin/hoppscotch-mcp",
          "env": {
            "HOPPSCOTCH_SERVER_URL": "https://hoppscotch.treyturner.info",
            "HOPPSCOTCH_TOOL_PROFILE": "core",
            "HOPPSCOTCH_STRICT_ENV": "true",
            "HOPPSCOTCH_CREDENTIAL_HELPER": "true"
          }
        },
        "linear-server": {
          "type": "http",
          "url": "https://mcp.linear.app/mcp"
        },
      }
    }
  EOT
}

module "dotfiles" {
  count                   = data.coder_workspace.me.start_count
  source                  = "registry.coder.com/coder/dotfiles/coder"
  version                 = "1.4.2"
  agent_id                = coder_agent.main.id
  default_dotfiles_branch = "main"
  default_dotfiles_uri    = "https://github.com/treyturner/dotfiles.git"
  description             = "Enter a URL for a [dotfiles repository](https://dotfiles.github.io) to personalize your workspace. Use an SSH URL (e.g. `git@host:user/repo`) if your Git provider restricts HTTPS cloning."
  dotfiles_branch         = null
  dotfiles_uri            = null
  manual_update           = false
  post_clone_script       = null
  user                    = null
}
