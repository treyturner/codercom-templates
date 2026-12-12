variable "openai_api_key" {
  description = "OpenAI API key for Codex CLI."
  type        = string
  sensitive   = true
  default     = ""
}

module "codex" {
  count                  = data.coder_workspace.me.start_count
  source                 = "registry.coder.com/coder-labs/codex/coder"
  version                = "5.5.0"

  agent_id               = coder_agent.main.id
  install_codex          = false
  codex_version          = "latest"
  workdir                = "/home/coder/dev"

  openai_api_key         = var.openai_api_key
  enable_ai_gateway      = false
  model_reasoning_effort = ""  
  base_config_toml       = ""
  icon                   = "/icon/openai.svg"

  mcp = <<-EOT
    [mcp_servers.playwright]
    command = "/bin/bash"
    args = [
      "-lc",
      "exec mise x node@22 -- npx --yes @playwright/mcp@latest --headless --browser chromium --isolated --executable-path \"$(find /ms-playwright -type f -name chrome -print -quit)\""
    ]
    startup_timeout_sec = 60
    tool_timeout_sec = 120
    default_tools_approval_mode = "prompt"

    [mcp_servers.hoppscotch]
    command = "/usr/local/bin/hoppscotch-mcp"
    env_vars = ["HOPPSCOTCH_DEFAULT_TEAM_ID"]

    [mcp_servers.hoppscotch.env]
    HOPPSCOTCH_SERVER_URL = "https://hoppscotch.treyturner.info"
    HOPPSCOTCH_TOOL_PROFILE = "core"
    HOPPSCOTCH_STRICT_ENV = "true"
    HOPPSCOTCH_CREDENTIAL_HELPER = "true"

    [mcp_servers.linear]
    url = "https://mcp.linear.app/mcp"
  EOT

  pre_install_script = <<-EOT
    #!/usr/bin/env bash
    set -euo pipefail

    installer="$(mktemp)"
    trap 'rm -f "$installer"' EXIT

    curl -fsSL https://chatgpt.com/codex/install.sh \
      -o "$installer" ||
    curl -fsSL https://releases.openai.com/codex/install.sh \
      -o "$installer" ||
    curl -fsSL https://github.com/openai/codex/releases/latest/download/install.sh \
      -o "$installer"

    sh "$installer"

    helper="$HOME/.codex/packages/standalone/current/bin/codex-code-mode-host"
    test -x "$helper"

    mkdir -p "$HOME/.local/bin"
    ln -sfn "$helper" "$HOME/.local/bin/codex-code-mode-host"
  EOT
  
  post_install_script = <<-EOT
    # Bootstrap Codex before launching ChatGPT Desktop. The agent's blocking startup
    # makes normal Coder SSH connections wait for this startup work to finish.
    if codex app-server daemon bootstrap --help >/dev/null 2>&1; then
      if ! codex app-server daemon bootstrap --remote-control; then
        echo "Warning: Codex app-server daemon bootstrap failed; after signing in, run 'codex app-server daemon bootstrap --remote-control'." >&2
      fi
    else
      echo "Warning: the installed Codex version does not support managed SSH app-server bootstrap." >&2
    fi

    install -d -m 0700 \
      /tmp/chatgpt-desktop \
      /tmp/chatgpt-desktop/xdg-runtime \
      /home/coder/.local/state/chatgpt-desktop

    export XDG_RUNTIME_DIR=/tmp/chatgpt-desktop/xdg-runtime

    if ! /usr/bin/supervisorctl \
        -c /etc/supervisor/chatgpt-desktop.conf \
        pid >/dev/null 2>&1; then
      /usr/bin/supervisord -c /etc/supervisor/chatgpt-desktop.conf
    fi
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
