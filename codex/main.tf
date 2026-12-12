terraform {
  required_providers {
    coder = {
      source = "coder/coder"
      version = "2.20.0"
    }
    docker = {
      source = "kreuzwerker/docker"
      version = "4.7.0"
    }
  }
}

locals {
  username = data.coder_workspace_owner.me.name
  workspace_image = "forgejo.treyturner.info/treyturner/codercom-webdev:ubuntu-1.65.2"
  dind_image = "docker:29.10.0-dind@sha256:4bbc7223f81db790097c6dea42fb93e05b8fead4f0431fbe6ccaba6e8473201c"
  docker_socket_gid = 996
}

variable "docker_socket" {
  default     = ""
  description = "(Optional) Docker socket URI"
  type        = string
}

provider "docker" {
  # Defaulting to null if the variable is an empty string lets us have an optional variable without having to set our own default
  host = var.docker_socket != "" ? var.docker_socket : null
}

data "coder_provisioner" "me" {}
data "coder_workspace" "me" {}
data "coder_workspace_owner" "me" {}
data "coder_parameter" "memory" {
  name         = "memory"
  display_name = "Memory (GB)"
  description  = "The amount of RAM to allocate to the workspace."
  type         = "number"
  default      = 4
  mutable      = true

  option {
    name  = "2 GB"
    value = 2
  }
  option {
    name  = "4 GB"
    value = 4
  }
  option {
    name  = "8 GB"
    value = 8
  }
  option {
    name  = "16 GB"
    value = 16
  }
}

data "coder_external_auth" "github" {
  id = "treyturner-github"
}

# Resolve mutable tags through their current registry digests. A changed digest
# updates docker_image.image_id, causing the corresponding container to be
# recreated from the newly pulled image.
data "docker_registry_image" "workspace" {
  name = local.workspace_image
}

resource "docker_image" "workspace" {
  name          = "${data.docker_registry_image.workspace.name}@${data.docker_registry_image.workspace.sha256_digest}"  

  # Images are cached on a provisioner Docker host shared by workspace states.
  keep_locally = true
}

resource "docker_image" "dind" {
  name         = local.dind_image
  keep_locally = true
}

resource "coder_agent" "main" {
  arch           = data.coder_provisioner.me.arch
  os             = "linux"

  startup_script_behavior = "blocking"

  startup_script = <<-EOT
    set -euo pipefail

    # Prepare user home with default files on first start.
    if [ ! -f ~/.init_done ]; then
      cp -rT /etc/skel ~
      touch ~/.init_done
    fi

    mkdir -p "$HOME/dev"

    # /home/coder is persistent and therefore masks files added there by newer
    # image revisions. Reconcile the image-declared Node version into the
    # persistent mise data directory on every start. mise is installed outside
    # the home volume at /usr/bin/mise.
    : "$${CODER_NODE_VERSION:?workspace image must set CODER_NODE_VERSION}"
    mise use --global --pin "node@$${CODER_NODE_VERSION}"
        
    cat > "$HOME/dev/AGENTS.md" <<'AGENTS_MD'
    # Workspace Guide for Agents

    ## Scope and repository boundaries

    `/home/coder/dev` is a container for unrelated repositories, not a repository itself. Each
    direct child may have different owners, conventions, toolchains, credentials, and release
    processes.

    - Resolve the repository root with `git rev-parse --show-toplevel` before acting.
    - Limit searches, builds, formatting, and edits to the requested repository. Don't treat
      sibling directories as dependencies unless repository documentation explicitly does so.
    - Read every applicable `AGENTS.md` from this workspace file down to the file being edited.
      Guidance closer to a file is more specific and takes precedence.
    - Do not create shared virtual environments, dependency directories, or project artifacts in
      `/home/coder/dev`; keep them inside the repository that owns them.
    - If a request does not identify a repository and more than one checkout is plausible, inspect
      the workspace and establish the intended target before making changes.

    ## Checking out a repository

    - Put each independent checkout in its own direct child directory, such as
      `/home/coder/dev/<repo-name>`. Do not initialize Git in `/home/coder/dev` itself.
    - Before cloning, verify that the destination does not already exist. An existing directory may
      contain another agent's checkout or uncommitted work.
    - Use the remote URL supplied by the user or the project's documented canonical remote. Both
      `git clone` and `gh repo clone` are available.
    - Do not embed access tokens in remote URLs or persist new credentials in repository files.
    - After checkout, enter the repository, resolve its actual root, and restart the first-pass
      inspection below. Repository-local instructions may refine this workspace guidance.

    ## First pass in a repository

    Before editing, build a small evidence-based map of the project:

    1. Run `git status --short --branch` and preserve all pre-existing work. Never discard, reset,
      clean, or overwrite unrelated changes.
    2. Read the root `AGENTS.md`, `README*`, `CONTRIBUTING*`, and relevant documents under `docs/`.
    3. Inspect manifests, lockfiles, version files, task runners, and CI workflows. These are the
      source of truth for setup and validation.
    4. Use `rg --files` and `rg` to find code and symbols; exclude generated or vendored trees.
    5. Check the scripts or task definitions before inventing commands. Prefer the same commands
      CI uses.
    6. Make the smallest coherent change, then run the narrowest relevant checks before broader
      validation.

    Useful reconnaissance commands:

    ```bash
    git rev-parse --show-toplevel
    git status --short --branch
    rg --files -g 'AGENTS.md' -g 'README*' -g 'CONTRIBUTING*'
    find . -maxdepth 2 -type f \
      \( -name 'package.json' -o -name 'pyproject.toml' -o -name 'Cargo.toml' \
      -o -name 'go.mod' -o -name 'Makefile' -o -name 'justfile' \
      -o -name '.tool-versions' -o -name 'mise.toml' \) -print
    ```

    ## Installed baseline tooling

    This image currently provides the following baseline (observed 2026-08-16). Versions can
    change, so query them when compatibility matters.

    - Ubuntu 26.04 LTS on x86-64, with Bash as the available interactive shell.
    - Git 2.54 and an authenticated GitHub CLI (`gh`) 2.46. If authentication or authorization
      fails, report the failing operation for operator resolution.
    - Search and data tools: `rg`, `fd`/`fdfind`, `jq`, Mike Farah `yq`, `curl`, and `wget`.
    - Build tools: GNU Make, CMake, Ninja, GCC, and G++.
    - Runtime manager: `mise`. Node.js 22 is currently activated through mise shims.
    - JavaScript: `node`, `npm`, `npx`, and `corepack`. `pnpm`, Yarn, Bun, and Deno are not part of
      the global baseline.
    - Python: system `python3` 3.14, `pip`/`pip3`, `pipx`, and `uv`. There is no baseline `python`
      alias outside a virtual environment.
    - Containers: Docker Engine and Docker Compose, with the current user in the `docker` group and
      access to the daemon.
    - Network access is available, but credentials for registries, hosts, APIs, and private
      dependencies are not guaranteed.

    Do not assume that Rust, Go, a JDK, .NET, databases, browsers, or cloud CLIs are installed.
    Check first. When a repository needs an absent tool, prefer its documented bootstrap process or
    a repository-scoped/version-managed installation over modifying the global system.

    ## Dependency and environment isolation

    Follow the repository's declared tool versions and lockfiles. Do not casually regenerate a
    lockfile or switch package managers.

    ### JavaScript and TypeScript

    - Honor `packageManager`, `.nvmrc`, `.node-version`, `.tool-versions`, or mise configuration.
    - Select npm, pnpm, or Yarn from the existing lockfile and documentation. Corepack can provision
      a project-declared pnpm or Yarn version when necessary.
    - Use the lockfile-preserving install mode intended by the project, especially when reproducing
      CI. Avoid global npm installs.
    - Discover commands in `package.json` rather than assuming names such as `test` or `build`.

    ### Python

    - Use a per-repository `.venv`; never install project dependencies into system Python.
    - Prefer `uv` when the repository has no established environment manager. A safe generic start
      is `uv venv .venv`, followed by activation or explicit `.venv/bin/...` commands.
    - Honor `pyproject.toml`, `uv.lock`, `poetry.lock`, requirements files, and Python version files.
      Python 3.14 is only the system default, not necessarily the project's supported version.
    - Do not introduce or replace a dependency manager merely because it is installed globally.

    ### Containers and services

    - Read the Compose file and environment examples before starting services.
    - Avoid fixed-name containers and be alert to port collisions with sibling repositories.
    - Stop only services started for the current task. Do not remove images, volumes, or unrelated
      containers unless explicitly requested.

    ## Editing and Git safety

    - Treat a dirty worktree as user-owned state. Work around unrelated modifications and report
      overlaps that cannot be handled safely.
    - Prefer targeted patches and preserve existing style, architecture, and line endings. Do not
      run repository-wide formatters for a local change unless the project requires it.
    - Do not commit, push, create branches or pull requests, amend history, or alter remotes unless
      the user requests that workflow.
    - Never commit secrets, local environment files, credentials, or generated dependency trees.
      Use tracked examples such as `.env.example` to infer required variable names.
    - Avoid printing tokens or entire environments in logs. When debugging configuration, inspect
      only the variables and files necessary for the task.

    ## Validation and handoff

    Validation should match the risk and scope of the change:

    - Start with focused tests for the changed behavior, then lint/type-check/build using documented
      project commands where relevant.
    - For a bug fix, add or update a regression test when the project has a suitable test layer.
    - Do not claim a check passed unless it was run. Distinguish failures caused by the change from
      missing dependencies, unavailable services, or pre-existing failures.
    - Review `git diff --check`, `git diff --stat`, and the final diff before handing off.
    - Summarize what changed, which checks ran and their results, and any remaining risks or manual
      steps. Mention file paths directly so the next agent can resume quickly.
    AGENTS_MD
    ````
  EOT

  metadata {
    display_name = "CPU Usage"
    key          = "0_cpu_usage"
    script       = "coder stat cpu"
    interval     = 10
    timeout      = 1
  }

  metadata {
    display_name = "RAM Usage"
    key          = "1_ram_usage"
    script       = "coder stat mem"
    interval     = 10
    timeout      = 1
  }

  metadata {
    display_name = "Home Disk"
    key          = "3_home_disk"
    script       = "coder stat disk --path $${HOME}"
    interval     = 60
    timeout      = 1
  }

  metadata {
    display_name = "CPU Usage (Host)"
    key          = "4_cpu_usage_host"
    script       = "coder stat cpu --host"
    interval     = 10
    timeout      = 1
  }

  metadata {
    display_name = "Memory Usage (Host)"
    key          = "5_mem_usage_host"
    script       = "coder stat mem --host"
    interval     = 10
    timeout      = 1
  }

  metadata {
    display_name = "Load Average (Host)"
    key          = "6_load_host"
    # get load avg scaled by number of cores
    script   = <<EOT
      echo "`cat /proc/loadavg | awk '{ print $1 }'` `nproc`" | awk '{ printf "%0.2f", $1/$2 }'
    EOT
    interval = 60
    timeout  = 1
  }

  metadata {
    display_name = "Swap Usage (Host)"
    key          = "7_swap_host"
    script       = <<EOT
      free -b | awk '/^Swap/ { printf("%.1f/%.1f", $3/1024.0/1024.0/1024.0, $2/1024.0/1024.0/1024.0) }'
    EOT
    interval     = 10
    timeout      = 1
  }
}

resource "coder_app" "chatgpt_desktop" {
  agent_id     = coder_agent.main.id
  slug         = "chatgpt-desktop"
  display_name = "ChatGPT Desktop"
  icon         = "/icon/openai.svg"

  url       = "http://127.0.0.1:14500/"
  subdomain = true
  share     = "owner"
  open_in   = "tab"

  healthcheck {
    url       = "http://127.0.0.1:14500/"
    interval  = 5
    threshold = 6
  }
}

resource "docker_volume" "home_volume" {
  name = "coder-${data.coder_workspace.me.id}-home"
  # Protect the volume from being deleted due to changes in attributes.
  lifecycle {
    ignore_changes = all
  }
  # Add labels in Docker to keep track of orphan resources.
  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  # This field becomes outdated if the workspace is renamed but can
  # be useful for debugging or cleaning out dangling volumes.
  labels {
    label = "coder.workspace_name_at_creation"
    value = data.coder_workspace.me.name
  }
}

# Share temporary bind-mount sources between the workspace and its daemon.
# Remove temporary files when the workspace stops; home and Docker data persist.
resource "docker_volume" "shared_tmp" {
  count = data.coder_workspace.me.start_count
  name  = "coder-${data.coder_workspace.me.id}-tmp"

  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  labels {
    label = "coder.workspace_name_at_creation"
    value = data.coder_workspace.me.name
  }
}

# Socket state is temporary and private to this workspace and its daemon.
resource "docker_volume" "docker_socket" {
  count = data.coder_workspace.me.start_count
  name  = "coder-${data.coder_workspace.me.id}-docker-sock"

  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  labels {
    label = "coder.workspace_name_at_creation"
    value = data.coder_workspace.me.name
  }
}

resource "docker_container" "workspace" {
  count = data.coder_workspace.me.start_count
  image = docker_image.workspace.image_id

  # Uses lower() to avoid Docker restriction on container names.
  name = "coder-${data.coder_workspace_owner.me.name}-${lower(data.coder_workspace.me.name)}"
  
  # Hostname makes the shell more user friendly: coder@my-workspace:~$
  hostname = data.coder_workspace.me.name
  
  restart = "always"

  memory = data.coder_parameter.memory.value * 1024
  
  # Use the docker gateway if the access URL is 127.0.0.1
  entrypoint = [
    "sh", "-c",
    replace(coder_agent.main.init_script, "/localhost|127\\.0\\.0\\.1/", "host.docker.internal")
  ]
  
  env        = [
    "CODER_AGENT_TOKEN=${coder_agent.main.token}",
    "DOCKER_HOST=unix:///docker-sock/docker.sock",
    # The home volume persists mise's installs and shims. Explicitly preserve
    # the image's intended shim path instead of relying on shell startup files.
    "PATH=/home/coder/.local/share/mise/shims:/home/coder/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
  ]
  
  networks_advanced {
    name = docker_network.workspace.name
  }

  host {
    host = "host.docker.internal"
    ip   = "host-gateway"
  }

  volumes {
    container_path = "/home/coder"
    volume_name    = docker_volume.home_volume.name
    read_only      = false
  }

  volumes {
    volume_name    = docker_volume.shared_tmp[count.index].name
    container_path = "/tmp"
  }

  volumes {
    volume_name    = docker_volume.docker_socket[count.index].name
    container_path = "/docker-sock"
  }

  depends_on = [docker_container.docker]

  # Codex needs unconfined seccomp and bubblewrap in the workspace image.
  security_opts = ["seccomp=unconfined", "apparmor=coder-codex-bwrap-v1"]

  # Add labels in Docker to keep track of orphan resources.
  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  labels {
    label = "coder.workspace_name"
    value = data.coder_workspace.me.name
  }
}


resource "docker_volume" "docker_volume" {
  name = "coder-${data.coder_workspace.me.id}-docker"

  lifecycle {
    ignore_changes = all
  }

  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  labels {
    label = "coder.workspace_name_at_creation"
    value = data.coder_workspace.me.name
  }
}

resource "docker_network" "workspace" {
  name = "coder-${data.coder_workspace.me.id}"

  labels {
    label = "coder.owner"
    value = data.coder_workspace_owner.me.name
  }
  labels {
    label = "coder.owner_id"
    value = data.coder_workspace_owner.me.id
  }
  labels {
    label = "coder.workspace_id"
    value = data.coder_workspace.me.id
  }
  labels {
    label = "coder.workspace_name_at_creation"
    value = data.coder_workspace.me.name
  }
}

resource "docker_container" "docker" {
  count = data.coder_workspace.me.start_count

  name       = "coder-${data.coder_workspace.me.id}-docker"
  image      = docker_image.dind.image_id
  hostname   = "docker"
  privileged = true
  restart    = "always"

  # Preserve docker:dind's dockerd-entrypoint.sh. It runs Docker's cgroup-v2
  # nesting setup before starting the daemon; bypassing it leaves child
  # containers in a threaded cgroup that cannot host systemd.
  # Start explicitly with "dockerd" so the image does not add TCP listeners.
  command = [
    "dockerd",
    "--host=unix:///docker-sock/docker.sock",
    "--dns=192.168.20.1",
    "--group=${local.docker_socket_gid}",
  ]

  # Also use the custom socket for CLI commands executed inside this sidecar.
  env = ["DOCKER_HOST=unix:///docker-sock/docker.sock"]

  networks_advanced {
    name    = docker_network.workspace.name
    aliases = ["docker"]
  }

  volumes {
    volume_name    = docker_volume.docker_volume.name
    container_path = "/var/lib/docker"
  }

  # Bind sources are resolved in this daemon container, not in the CLI's
  # workspace container. Both must see these files at identical paths.
  volumes {
    volume_name    = docker_volume.home_volume.name
    container_path = "/home/coder"
  }

  volumes {
    volume_name    = docker_volume.shared_tmp[count.index].name
    container_path = "/tmp"
  }

  volumes {
    volume_name    = docker_volume.docker_socket[count.index].name
    container_path = "/docker-sock"
  }

  upload {
    file        = "/etc/docker/daemon.json"
    permissions = "0644"

    content = jsonencode({
      builder = {
        gc = {
          enabled              = true
          defaultReservedSpace = "10GB"
          defaultMaxUsedSpace  = "40GB"
          defaultMinFreeSpace  = "20GB"
        }
      }

      "log-driver" = "json-file"
      "log-opts" = {
        "max-size" = "10m"
        "max-file" = "3"
      }
    })
  }
}