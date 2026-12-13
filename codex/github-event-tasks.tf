data "coder_parameter" "github_event_tasks" {
  name         = "github_event_tasks"
  display_name = "GitHub event tasks"
  description  = "Start full-access Codex chats that can resolve GitHub events and merge reviewed pull requests."
  type         = "bool"
  form_type    = "switch"
  mutable      = true
  default      = "false"
}

data "coder_parameter" "github_event_subscriptions" {
  name         = "github_event_subscriptions"
  display_name = "GitHub event subscriptions"
  description  = "Enter one owner/repo per line followed by one or more space-separated event names."
  type         = "string"
  form_type    = "textarea"
  mutable      = true
  default      = ""
}

resource "coder_script" "github_event_tasks" {
  count = data.coder_workspace.me.start_count > 0 && data.coder_parameter.github_event_tasks.value == "true" ? 1 : 0

  agent_id           = coder_agent.main.id
  display_name       = "Poll GitHub events"
  run_on_start       = true
  start_blocks_login = false
  cron               = "0 */5 * * * *"
  timeout            = 270

  script = <<-BASH
    #!/bin/bash
    set -eu
    umask 077
    socket="$${CODEX_HOME:-$HOME/.codex}/app-server-control/app-server-control.sock"
    [[ -S "$socket" ]] || exit 0
    guard="$HOME/.local/lib/github-event-tasks/pr_gate.py"
    install -d -m 700 "$(dirname "$guard")"
    tmp=$(mktemp "$guard.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    cat > "$tmp" <<'GITHUB_EVENT_PR_GATE'
    ${file("${path.module}/github-event-tasks/pr_gate.py")}
    GITHUB_EVENT_PR_GATE
    mv -f "$tmp" "$guard"
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
    exec /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script - <<'GITHUB_EVENT_POLLER'
    ${file("${path.module}/github-event-tasks/poll.py")}
    GITHUB_EVENT_POLLER
  BASH
}

data "coder_script_order" "github_event_tasks" {
  rule {
    phase = "start"
    run   = ["coder_script.github_event_tasks"]
    after = ["module.codex"]
  }
}
