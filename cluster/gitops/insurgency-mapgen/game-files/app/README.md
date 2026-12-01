# insurgency-mapgen game files

The build service needs two Insurgency (2014) installs, downloaded by the Jobs in `hr.yaml` (an app-template release, which also creates the volumes):

- `dedicated-server`: app 237410, anonymous. The workers clone it per pod (generic
  ephemeral volume with this PVC as `dataSource`) and run `srcds_x64.exe` under Wine.
- `client-windows`: app 222880 for Windows, whose `bin/` holds vbsp, vvis and vrad.
  It needs the project's Steam account, so it needs two manual steps once:
  1. Create the Secret `steam-account` with key `STEAM_ACCOUNT` (the account name is
     never committed: this repository is public).
  2. Log in once interactively so steamcmd saves the login on the `steam-home` volume:
     `kubectl -n insurgency-mapgen run steam-login --rm -it --overrides=…` mounting
     `steam-home` at `/root/.local/share/Steam`, then `steamcmd +login <account> +quit`
     and the Steam Guard code from email.
  Then re-run the downloads:
  `flux -n insurgency-mapgen reconcile helmrelease insurgency-mapgen-game-files --force`.
  Until then the client download job skips itself.

The downloads are Helm hooks: they run after every install and upgrade of the
release, and a forced reconcile runs them again (for example after a game update).

Both are ext4 (Ceph RBD): the game's 32-bit tools and binaries break on 64-bit inode
numbers (CephFS, XFS). Build artifacts are on CephFS (`build-artifacts`), shared by the
gateway and the workers; they hold only what the builds produced, never game files.
