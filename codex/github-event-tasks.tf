data "coder_parameter" "github_event_tasks" {
  name         = "github_event_tasks"
  display_name = "GitHub event tasks"
  description  = "Run subscribed GitHub event handlers. Conflict resolution uses full-access Codex chats."
  type         = "bool"
  form_type    = "switch"
  mutable      = true
  default      = "false"
}

data "coder_parameter" "github_event_subscriptions" {
  name         = "github_event_subscriptions"
  display_name = "GitHub event subscriptions"
  description  = "Enter owner/repo followed by space-separated event names. Use @me KeepWorkflowsAlive for owned repositories."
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
  cron               = "0 */15 * * * *"
  timeout            = 270

  script = <<-BASH
    #!/bin/bash
    set -eu
    umask 077
    tools_dir="$HOME/.local/lib/github-event-tasks"
    bin_dir="$HOME/.local/bin"
    install -d -m 700 "$tools_dir"
    mkdir -p "$bin_dir"
    staging=$(mktemp -d "$tools_dir/.install.XXXXXX")
    trap 'rm -f "$staging/poll.py" "$staging/pr_gate.py" "$staging/github-event-tasks"; rmdir "$staging"' EXIT
    cat > "$staging/pr_gate.py" <<'GITHUB_EVENT_PR_GATE'
    ${file("${path.module}/github-event-tasks/pr_gate.py")}
    GITHUB_EVENT_PR_GATE
    cat > "$staging/poll.py" <<'GITHUB_EVENT_POLLER'
    ${file("${path.module}/github-event-tasks/poll.py")}
    GITHUB_EVENT_POLLER
    cat > "$staging/github-event-tasks" <<'GITHUB_EVENT_CLI'
    #!/bin/bash
    exec /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script "$HOME/.local/lib/github-event-tasks/poll.py" "$@"
    GITHUB_EVENT_CLI
    chmod 700 "$staging/github-event-tasks"
    mv -f "$staging/poll.py" "$staging/pr_gate.py" "$tools_dir/"
    mv -f "$staging/github-event-tasks" "$bin_dir/"
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
    "$bin_dir/github-event-tasks"
  BASH
}

resource "coder_script" "keep_workflows_alive" {
  count = data.coder_workspace.me.start_count > 0 && data.coder_parameter.github_event_tasks.value == "true" ? 1 : 0

  agent_id           = coder_agent.main.id
  display_name       = "Keep GitHub workflows alive"
  run_on_start       = true
  start_blocks_login = false
  cron               = "CRON_TZ=UTC 0 17 3 * * *"

  script = <<-BASH
    #!/bin/bash
    set -eu
    umask 077
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
    exec /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script - --keep-workflows-alive <<'GITHUB_EVENT_POLLER'
    ${file("${path.module}/github-event-tasks/poll.py")}
    GITHUB_EVENT_POLLER
  BASH
}

resource "coder_script" "dependabot_batches" {
  count = data.coder_workspace.me.start_count > 0 && data.coder_parameter.github_event_tasks.value == "true" && length(regexall("(?m)^[^#\n]*[ \t](StackDependabotUpdates|ResolveDependabotAlerts)([ \t#]|$)", data.coder_parameter.github_event_subscriptions.value)) > 0 ? 1 : 0

  agent_id           = coder_agent.main.id
  display_name       = "Track Dependabot batches"
  run_on_start       = true
  start_blocks_login = false
  cron               = "0 */15 * * * *"
  timeout            = 270

  script = <<-BASH
    #!/bin/bash
    set -eu
    umask 077
    scripts=$(mktemp -d)
    trap 'rm -f "$scripts"/*.py; rmdir "$scripts"' EXIT
    cat > "$scripts/poll.py" <<'GITHUB_EVENT_POLLER'
    ${file("${path.module}/github-event-tasks/poll.py")}
    GITHUB_EVENT_POLLER
    cat > "$scripts/dependabot.py" <<'DEPENDABOT_POLLER'
    ${file("${path.module}/github-event-tasks/dependabot.py")}
    DEPENDABOT_POLLER
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
    cat > "$scripts/alerts.py" <<'ALERT_MODULE'
    ${file("${path.module}/github-event-tasks/alerts.py")}
    ALERT_MODULE
    cat > "$scripts/alert_graph.py" <<'ALERT_MODULE'
    ${file("${path.module}/github-event-tasks/alert_graph.py")}
    ALERT_MODULE
    cat > "$scripts/alert_repair.py" <<'ALERT_MODULE'
    ${file("${path.module}/github-event-tasks/alert_repair.py")}
    ALERT_MODULE
    export PYTHONDONTWRITEBYTECODE=1
    /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script "$scripts/dependabot.py"
  BASH
}

data "coder_script_order" "github_event_tasks" {
  rule {
    phase = "start"
    run   = ["coder_script.github_event_tasks"]
    after = ["module.codex"]
  }
}
