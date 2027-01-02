
# Appended to the shared workspace tests so the event scripts use the same mocks.
run "event_script_sizes" {
  command = plan

  override_data {
    target = data.coder_parameter.github_event_tasks
    values = { value = "true" }
  }

  override_data {
    target = data.coder_parameter.github_event_subscriptions
    values = {
      value = <<-SUBSCRIPTIONS
        example/firmware ResolveUpstreamMergeConflict KeepWorkflowsAlive
        example/site StackDependabotUpdates ResolveDependabotAlerts
        example/tests ResolveDependabotAlerts
        example/docker-widget RepairUpstreamContainerBuild
        @me WatchOwnedRepos
      SUBSCRIPTIONS
    }
  }

  # Bash receives each script in one argv entry. Measure UTF-8 bytes via base64:
  # 128 KiB encoded allows 96 KiB raw, leaving 32 KiB for growth and the final NUL.
  assert {
    condition = alltrue([
      for script in [
        coder_agent.main.startup_script,
        coder_script.github_event_tasks[0].script,
        coder_script.keep_workflows_alive[0].script,
        coder_script.dependabot_batches[0].script,
      ] : length(base64encode(script)) <= 128 * 1024
    ])
    error_message = "Keep each rendered Codex startup script within the 96 KiB budget for bash -c."
  }
}
