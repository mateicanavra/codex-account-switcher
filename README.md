# Codex Account Switcher

Switch saved Codex accounts from Raycast on **This Mac**, a configured Mac over SSH, or **All** configured Macs. The extension switches the saved account, reopens Desktop, and checks the selected account and workspace against the running managed app server on each selected Mac.

Light and dark icons follow Raycast’s appearance automatically.

Accounts and their names come from Codex Switcher. Add or rename accounts there, then refresh the list in Raycast.

This Raycast command requires a saved ChatGPT account with a verifiable workspace. Use the native Codex Switcher app for API-key accounts.

Switching to a different account force closes Codex and its child processes, including running sessions, before changing the account. Running tasks in those processes are interrupted. Selecting the already active account leaves its running sessions alone and still checks the managed app server.

The check reports whether the running app server matches the selected account and workspace. A mismatch means the app server is using a different account or workspace. An unknown result means the helper could not get a complete workspace readback, for example because the server is unavailable. Either outcome can follow a successful saved-account change. The workspace check does not restart or switch the managed app server. It checks the shared app server, while the separately running Desktop app is only checked for launch.

Switcher verifies the macOS process on the same connection that carries the workspace read. A legacy, unmanaged or replaced app server cannot confirm the selection. Codex may contact its provider during initialization or workspace discovery. The helper requests no token refresh explicitly. The `--check` option remains a saved-account preflight and opens no app-server connection.

An explicit selection or reselection records the latest requested workspace on the target Mac, before the account change or app launch. The helper records when it has verified the saved selection so a failed launch or readback can be diagnosed separately. This record contains an opaque identity fingerprint and operation reference. It carries no credentials and cannot certify the running app server. A preflight creates no selection record.

Each explicit selection supersedes the previous one. Recovery of a committed selection uses its existing operation reference. The recovery owner must recheck the current selection and effective workspace before acting, even if the helper previously verified the saved selection. If the native switch completed but the helper exited before recording that confirmation, recovery requires a fresh match against native selection and authentication.

Before submitting recovery, the helper marks the current selection under its per-Mac lock. Another invocation can verify that selection’s workspace, while the same recovery operation cannot submit again. A crash after marking may leave the result unverified even if the recovery command did not run.

## Install on this Mac

You need macOS, Raycast, the Codex desktop app, Python 3, Node.js 22.22.2 or later, and npm. Install [Codex Switcher](https://github.com/Lampese/codex-switcher/releases) with its bundled `codex-web` executable and save at least one account. Tested with Codex Switcher 0.2.20.

1. Clone this repository and open its directory:

   ```sh
   git clone https://github.com/mateicanavra/codex-account-switcher.git
   cd codex-account-switcher
   ```

2. Install dependencies and the helper:

   ```sh
   npm ci
   npm run setup
   ```

   The helper is installed at `/Users/Shared/Codex Account Switcher/switch-codex-account.py`.

3. Import the extension into Raycast:

   ```sh
   npm run dev
   ```

   After the build, press `Ctrl+C`. The extension stays installed. Run `npm run dev` again after source changes.

4. Open **Switch Codex Account**, select **This Mac**, and choose an account. Local switching works immediately; device configuration is optional until you add other Macs.

## Add another Mac

Each target needs Codex, Codex Switcher with saved accounts, and Python 3. Configure passwordless SSH aliases such as `laptop` and `desktop` on the Mac running Raycast.

1. Verify that SSH works without a password prompt, then install the helper on the target:

   ```sh
   ssh laptop hostname
   npm run setup -- --host laptop
   ```

2. Get each Mac's identity. Run `npm run identify` on this Mac. For a remote Mac, run:

   ```sh
   ssh laptop 'python3 "/Users/Shared/Codex Account Switcher/switch-codex-account.py" --identify'
   ```

   Copy the `identity` value from the returned JSON; keep this output private.

3. Edit `~/.config/codex-account-switcher/devices.json` using [config/devices.example.json](config/devices.example.json). Add every Mac you want to target. Include this Mac if you want it in **All** or available by name from another Mac:

   ```json
   {
     "devices": [
       {
         "id": "desktop",
         "name": "Desktop",
         "ssh": "desktop",
         "identity": "<identity hash from the desktop>"
       },
       {
         "id": "laptop",
         "name": "Laptop",
         "ssh": "laptop",
         "identity": "<identity hash from the laptop>"
       }
     ]
   }
   ```

   Use unique IDs and the returned 64-character identity hashes. Every entry needs an SSH alias. The IDs `local` and `all` are reserved.

4. Run setup again for each remote alias to copy the completed configuration:

   ```sh
   npm run setup -- --host laptop
   ```

   Setup installs the helper and copies configuration to the SSH user's home directory. Local setup preserves existing configuration.

5. Select the configured Mac in **Switch Codex Account**. To run the Raycast command there too, follow the source installation steps.

Keep device configuration private at the path above; it is ignored by Git. Raycast Cloud Sync can sync settings; install source and helper files separately where needed.

## Switching all Macs

**All** requires at least two configured Macs and affects only that configured set. It lists accounts present everywhere, matched by ChatGPT user and workspace identifiers rather than account names. Credentials stay on each Mac; identifiers are derived locally.

The extension checks every target's reachability, machine identity, and account availability before any switch starts. After these checks pass, Macs switch concurrently. Raycast reports the result for each Mac and reports success only when every managed app server verifies the requested workspace. Use the same release of the account helper on each Mac.

For duplicate sessions of the same account and workspace, the extension preserves the active session when possible, otherwise choosing the freshest consistently.

## Troubleshooting

| What you see | What to check |
| --- | --- |
| No saved accounts | Add an account in Codex Switcher on the selected Mac, then refresh Raycast. |
| SSH cannot connect or asks for a password | Test `ssh laptop hostname`; check the alias, SSH key, and whether the Mac is awake. |
| Machine identity does not match | Check the SSH alias and enrolled identity. A failed remote request never switches this Mac instead. |
| Helper is missing | Run `npm run setup` on the affected Mac. |
| Codex Switcher or `codex-web` is missing | Install Codex Switcher with its bundled executable on the affected Mac. |
| An account is absent from All | Save that ChatGPT account and workspace on every configured Mac, then refresh. |
| Codex cannot be force closed | Check permissions and any macOS administrator prompt on that Mac. Its account stays unchanged if closing fails. |
| Codex cannot reopen | Open Codex manually. Check its installation and any macOS permission prompt. |
| Managed app server workspace differs | The saved selection and managed app server disagree. Check the managed app server on that Mac before resuming work that depends on the selection. |
| Managed app server workspace could not be verified | Check that the managed app server is running and supports workspace readback. If the result asks for a helper update, run setup for that Mac again. |

## Development and sharing

Run the checks from the repository root:

```sh
npm test
npm run typecheck
npm run build
```

Tests cover account identity matching, preflight checks, and concurrent switching.

GitHub provides source for local installation. A Raycast Store listing requires separate submission and review through [Raycast's publishing process](https://developers.raycast.com/basics/publish-an-extension).
