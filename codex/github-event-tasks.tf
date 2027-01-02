data "coder_parameter" "github_event_tasks" {
  name         = "github_event_tasks"
  display_name = "GitHub event tasks"
  description  = "Run subscribed GitHub event handlers. Merge conflict and container build repairs use full-access Codex chats."
  type         = "bool"
  form_type    = "switch"
  mutable      = true
  default      = "false"
}

data "coder_parameter" "github_event_subscriptions" {
  name         = "github_event_subscriptions"
  display_name = "GitHub event subscriptions"
  description  = "Enter owner/repo followed by event names. Use @me for KeepWorkflowsAlive or WatchOwnedRepos (preview)."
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
    set -euo pipefail
    umask 077
    tools_dir="$HOME/.local/lib/github-event-tasks"
    bin_dir="$HOME/.local/bin"
    install -d -m 700 "$tools_dir"
    mkdir -p "$bin_dir"
    staging=$(mktemp -d "$tools_dir/.install.XXXXXX")
    trap 'rm -f "$staging/poll.py" "$staging/pr_gate.py" "$staging/watch_owned.py" "$staging/github-event-tasks"; rmdir "$staging"' EXIT
    cat > "$staging/pr_gate.py" <<'GITHUB_EVENT_PR_GATE'
    ${file("${path.module}/github-event-tasks/pr_gate.py")}
    GITHUB_EVENT_PR_GATE
    cat > "$staging/watch_owned.py" <<'GITHUB_EVENT_WATCH_OWNED'
    ${file("${path.module}/github-event-tasks/watch_owned.py")}
    GITHUB_EVENT_WATCH_OWNED
    base64 --decode <<'GITHUB_EVENT_POLLER' | gzip -dc > "$staging/poll.py"
    ${base64gzip(file("${path.module}/github-event-tasks/poll.py"))}
    GITHUB_EVENT_POLLER
    cat > "$staging/github-event-tasks" <<'GITHUB_EVENT_CLI'
    #!/bin/bash
    exec /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script "$HOME/.local/lib/github-event-tasks/poll.py" "$@"
    GITHUB_EVENT_CLI
    chmod 700 "$staging/github-event-tasks"
    mv -f "$staging/watch_owned.py" "$staging/pr_gate.py" "$staging/poll.py" "$tools_dir/"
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
  timeout            = 270

  script = <<-BASH
    #!/bin/bash
    set -euo pipefail
    umask 077
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
    base64 --decode <<'GITHUB_EVENT_POLLER' | gzip -dc | /usr/local/bin/uv run --no-project --python /usr/bin/python3 --script - --keep-workflows-alive
    ${base64gzip(file("${path.module}/github-event-tasks/poll.py"))}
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
    set -euo pipefail
    umask 077
    scripts=$(mktemp -d)
    trap 'rm -f "$scripts"/*.py; rmdir "$scripts"' EXIT
    # Coder passes this entire script as one bash -c argument (128 KiB on Linux with 4 KiB pages).
    %{for name in ["poll", "dependabot", "alerts", "alert_graph", "alert_repair", "alert_review", "pr_gate"]}
    base64 --decode <<'WORKER_GZIP' | gzip -dc > "$scripts/${name}.py"
    ${base64gzip(file("${path.module}/github-event-tasks/${name}.py"))}
    WORKER_GZIP
    %{endfor}
    export GITHUB_EVENT_SUBSCRIPTIONS_B64='${base64encode(data.coder_parameter.github_event_subscriptions.value)}'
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
