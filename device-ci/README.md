# DXD device CI

Push to main as usual from an enrolled Mac. A Git pre-push hook checks the committed snapshot offline in OrbStack. It sends GitHub a signed pass receipt only when the whole local check passes. The existing Blacksmith job verifies the receipt, skips just the covered work, and continues any hosted steps. There is no Actions runner, polling service, webhook, VPN or idle job waiting for the Mac.

Run `dxd-ci` from the directory containing your clones to see the enrolled repositories. Successful pushes print a short result. Failures print the full log and stop the push. Use `DXD_CI=verbose git push` to follow a check live.

| In a repository | Effect |
| --- | --- |
| `dxd-ci status` | Check the hook, signer, pinned inputs, image and OrbStack. |
| `dxd-ci check` | Run the check for the signed commit locally without posting anything. |
| `dxd-ci enable` | Review and refresh the trusted image and definition, test them and enable this clone. |
| `dxd-ci disable` | Remove this local hook and its pins. Leave other hooks intact. |
| `DXD_CI=hosted git push` | Push without generating a new receipt. |

Choose **Re-run jobs** on GitHub to force a full Blacksmith run, even for a previously checked commit. A previous successful pre-push for the identical update can still be used on its first run. Like other Git pre-push hooks, this runs before the remote accepts the update, including on dry runs.

## Routing

- Only one fast-forward update of the enrolled origin's main branch from local main qualifies. Every new commit must be SSH-signed with an approved Git key. Merge commits, pushes of more than 20 commits, unsigned commits, other branches, forks, pull requests, manual dispatches and reruns stay hosted.
- Missing tools, a stopped engine, a missing image, changed dependency inputs, or a changed recipe or workflow use Blacksmith. After reviewing a change, run `dxd-ci enable` to refresh. A failure, timeout or lost exit status after starting a check **stops the push**. Fix the failure before pushing.
- The repository variable `DXD_CI_RECEIPT` contains a timestamp, elapsed seconds and an OpenSSH signature, no secret. The pinned verifier accepts only a first-attempt main push matching the repository, workflow filename, job ID, full before and after commits and a 30-minute validity window. An invalid, unavailable or overwritten receipt runs the hosted steps. A receipt never authorizes deploying, signing or publishing.
- Keep compatibility, release and credentialed steps on Blacksmith. Do not skip artifact producers unless their outputs are independently restored and verified. The hook never downloads a pull request, listens for work, or reads a workflow to execute it.

## Install on a trusted Mac

Use an audited checkout of this repository, Git with configurable hooks (`git hook list pre-push`), Python 3.9+, OpenSSH with SSH signatures, the local OrbStack context, and an existing GitHub CLI login with repository Actions variable access. No organization runner access is needed.

1. Provision a **dedicated** Ed25519 signing key at `~/.config/dxd-ci/receipt`, with its public key beside it as `receipt.pub`. Keep the directory private and the private key readable only by its owner. Add only the public key as `dxd ssh-ed25519 ...` in `allowed_signers` after review. Rotate or revoke by updating that file and the verifier commit pinned by each consumer.
2. Put trusted Git commit signing **public** keys in `~/.config/dxd-ci/commits` using OpenSSH allowed-signers format, one `developer ssh-ed25519 ...` line per key. These are separate from the receipt key.
3. Run `python3 -I device-ci/install.py` and put `~/.local/bin` on PATH. The command runs an installed copy in isolated Python mode. It never imports Python from the repository being pushed.
4. In each selected checkout, review the recipe, workflow, dependency manifests and lockfiles on signed main. Run `dxd-ci enable`. For a checkout with work in progress, fetch and review origin/main and use `dxd-ci enable --from-origin` to leave the checkout untouched. Enrollment uses the shared Git directory for that clone, including linked worktrees.

Only **explicit enrollment** prepares dependencies online. A fixed Dockerfile receives package manifests and lockfiles only. Package installation scripts are disabled during that step. The offline check uses the resulting image ID, committed Git objects over stdin, a non-root user, dropped capabilities, resource limits and no networking, bind mounts, Docker socket, host credentials or working directory files. Deleting an image is safe. The next push falls back until the image is prepared again.

## Add a consumer

Use a single non-matrix Linux job. Add `.github/device-ci.sh` with a line such as `# dxd-ci: ci.yml verify node22`, then `set -euo pipefail` and the equivalent offline install and check commands. The three fields are the workflow filename, job ID and a profile in `images.py`. Pin this action to a reviewed full commit ID.

```yaml
- name: Verify device check
  id: device
  if: github.event_name == 'push' && github.ref == 'refs/heads/main' && github.repository == 'designxdevelop/example' && github.run_attempt == 1 && vars.DXD_CI_RECEIPT != ''
  continue-on-error: true
  uses: designxdevelop/.github/device-ci@REVIEWED_COMMIT_SHA
  with:
    receipt: ${{ vars.DXD_CI_RECEIPT }}
- name: Hosted check
  if: steps.device.outcome != 'success' || steps.device.outputs.verified != 'true'
  run: ./run-hosted-check
```

Only guard steps the recipe covers. Keep all original conditions on a miss. Verify one signed push and a hosted rerun before relying on the integration. Run `python3 -B -m unittest -v` in this directory for offline protocol and hook tests.
