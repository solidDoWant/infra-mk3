# Antigravity CLI (`agy`), signed in to Google with no `agy login` in the
# workspace.
#
# Antigravity has no long-lived token like `claude setup-token`. Instead, its
# saved sign-in (a Google OAuth refresh token, in the coder-antigravity-oauth-token
# Secret) is copied into the workspace. With no OS keyring - the VM has no D-Bus
# session bus - `agy` keeps its sign-in in a file, so it reads the copy, and
# writes refreshed access tokens back to it.

# Parameters
locals {
  antigravity_order_start = local.claude_order_start + local.claude_size
  antigravity_size        = 1
}

data "coder_parameter" "enable_antigravity" {
  count = local.allow_cloud_llm_tools ? 1 : 0

  type        = "bool"
  name        = "Enable Antigravity"
  default     = "true"
  description = "Install the Antigravity CLI (agy), signed in to the shared Google account."
  mutable     = true
  icon        = "/icon/antigravity.svg"
  order       = local.antigravity_order_start + 0
}

locals {
  enable_antigravity = local.allow_cloud_llm_tools && tobool(data.coder_parameter.enable_antigravity[0].value)
}

# Resources
data "kubernetes_secret_v1" "antigravity_oauth_token" {
  count = local.allow_cloud_llm_tools ? 1 : 0

  metadata {
    name      = "coder-antigravity-oauth-token"
    namespace = local.namespace
  }
}

locals {
  antigravity_credential = local.enable_antigravity ? data.kubernetes_secret_v1.antigravity_oauth_token[0].data["antigravity-oauth-token-unified"] : ""
}

# Installs `agy` on first start (it updates itself after that) and seeds its
# sign-in. The sign-in is passed in the script, not an environment variable,
# so it stays out of the environment of every process in the workspace; `agy`
# also keeps its own agents from reading the file.
resource "coder_script" "antigravity" {
  count = local.enable_antigravity ? 1 : 0

  agent_id     = coder_agent.main.id
  display_name = "Antigravity CLI"
  icon         = "/icon/antigravity.svg"

  run_on_start       = true
  start_blocks_login = false
  timeout            = 600 # seconds

  script = <<-EOT
    #!/usr/bin/env bash

    set -euo pipefail

    BIN_DIR="$HOME/.local/bin"
    export PATH="$BIN_DIR:$PATH"

    if [ ! -x "$BIN_DIR/agy" ]; then
      # The installer checks the download against the release manifest's
      # SHA-512 and installs to ~/.local/bin.
      curl -fsSL https://antigravity.google/cli/install.sh | bash
    fi
    # ~/.local/bin may not be on the workspace PATH; Coder's script bin
    # directory is.
    if [ -n "$${CODER_SCRIPT_BIN_DIR:-}" ]; then
      ln -sf "$BIN_DIR/agy" "$CODER_SCRIPT_BIN_DIR/agy"
    fi

    # Seed the sign-in on first start, and again whenever the Secret changes
    # (a new sign-in). Otherwise keep the file: `agy` refreshes it in place.
    CLI_DIR="$HOME/.gemini/antigravity-cli"
    CREDENTIAL="$CLI_DIR/antigravity-oauth-token-unified"
    MARKER="$CLI_DIR/.coder-seeded-credential-sha256"
    SEED_SHA256="${sha256(local.antigravity_credential)}"
    install -d -m 700 "$HOME/.gemini" "$CLI_DIR"
    if [ ! -s "$CREDENTIAL" ] || [ "$(cat "$MARKER" 2>/dev/null || true)" != "$SEED_SHA256" ]; then
      (
        umask 077
        printf '%s' '${base64encode(local.antigravity_credential)}' | base64 -d > "$CREDENTIAL.tmp"
        mv "$CREDENTIAL.tmp" "$CREDENTIAL"
        printf '%s\n' "$SEED_SHA256" > "$MARKER"
      )
      echo "Seeded the Antigravity sign-in."
    fi
    # `agy login` also leaves this empty file, and without it `agy` treats the
    # sign-in as missing.
    (umask 077 && : >> "$CREDENTIAL-session")

    if agy login --status >/dev/null 2>&1; then
      echo "Antigravity CLI $(agy --version) is signed in."
    else
      echo "Antigravity CLI is not signed in: the shared sign-in may have been revoked. Renew the coder-antigravity-oauth-token Secret."
    fi
  EOT
}

# Launches an interactive session in the workspace directory.
resource "coder_app" "antigravity" {
  count = local.enable_antigravity ? 1 : 0

  agent_id     = coder_agent.main.id
  slug         = "antigravity"
  display_name = "Antigravity"
  icon         = "/icon/antigravity.svg"
  open_in      = "slim-window"
  command      = <<-EOT
    #!/usr/bin/env bash
    set -e
    cd "${local.repo_directory}"
    exec agy
  EOT
}
