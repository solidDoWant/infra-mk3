# insurgency-mapgen game files

The build service needs two Insurgency (2014) installs, downloaded by the Jobs in `hr.yaml` (an app-template release, which also creates the volumes):

- `dedicated-server`: app 237410, anonymous. The workers clone it per pod (generic
  ephemeral volume with this PVC as `dataSource`): `srcds_x64.exe` under Wine generates
  navs, and `srcds_linux` runs the bot rounds.
- `client-windows`: app 222880 for Windows, whose `bin/` holds vbsp, vvis and vrad.
  It logs in as the project's Steam account from `steam-account.sops.yaml`
  (`STEAM_ACCOUNT`, `STEAM_PASSWORD`; the account has Steam Guard off, so no code is
  asked for). Change them with `sops edit steam-account.sops.yaml`.

The downloads are Helm hooks: they run after every install and upgrade of the
release, and a forced reconcile runs them again (for example after a game update):
`flux -n insurgency-mapgen reconcile helmrelease insurgency-mapgen-game-files --force`.

Both are ext4 (Ceph RBD): the game's 32-bit tools and binaries break on 64-bit inode
numbers (CephFS, XFS). Build artifacts are on CephFS (`build-artifacts`), shared by the
gateway and the workers; they hold only what the builds produced, never game files.
