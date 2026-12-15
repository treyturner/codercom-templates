mock_provider "coder" {
  mock_data "coder_workspace" {
    defaults = {
      id          = "00000000-0000-0000-0000-000000000001"
      name        = "ci-test"
      start_count = 1
      transition  = "start"
    }
  }

  mock_data "coder_workspace_owner" {
    defaults = {
      id   = "00000000-0000-0000-0000-000000000002"
      name = "ci"
    }
  }

  mock_data "coder_parameter" {
    defaults = { value = "4" }
  }

  mock_data "coder_provisioner" {
    defaults = { arch = "amd64" }
  }
}

mock_provider "docker" {
  mock_data "docker_registry_image" {
    defaults = { sha256_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" }
  }
}

run "start_workspace" {
  command = plan

  assert {
    condition     = length(docker_container.workspace) == 1 && length(docker_container.docker) == 1
    error_message = "A running workspace must plan both workspace and Docker-in-Docker containers."
  }
}

run "stop_workspace" {
  command = plan

  override_data {
    target = data.coder_workspace.me
    values = {
      id          = "00000000-0000-0000-0000-000000000001"
      name        = "ci-test"
      start_count = 0
      transition  = "stop"
    }
  }

  assert {
    condition     = length(docker_container.workspace) == 0 && length(docker_container.docker) == 0
    error_message = "A stopped workspace must omit both containers."
  }

  assert {
    condition     = docker_volume.home_volume.name == "coder-00000000-0000-0000-0000-000000000001-home"
    error_message = "A stopped workspace must retain its workspace-specific home volume."
  }
}
