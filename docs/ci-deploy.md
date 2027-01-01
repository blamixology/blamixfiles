# Sync or deploy from CI

A profile saved in the app can live in your repository and run on a CI machine.

## 1. Export it

In the folder of your repository:

```
blamixfiles profile export "Deploy web" -o deploy.yaml
```

The file names the site; it holds no address, user or password. With `-o`, a local folder inside the
repository is written relative to the file.

```yaml
blamixfiles: 1
type: sync            # or: deploy
name: Deploy web
site: web             # replaced on CI by --site
local: dist
remote: /var/www
options:
  direction: upload
  mirror: true
```

A sync's command and webhook are left out: run those as further steps of the job. A deploy keeps its
`before` and `after` commands (they run on the server), so look at them for passwords before committing.

Run a file only if you trust it: it says which folder is copied to which.

## 2. Run it

On your computer, with your saved site: `blamixfiles sync -f deploy.yaml --dry-run`.

On CI there is no vault, so give the server with `--site`. A deploy file runs the same way with
`blamixfiles deploy -f`.

## GitHub Actions

Add two repository secrets:

- `DEPLOY_KEY`: a private SSH key made for this job (`blamixfiles keygen`, without a passphrase), whose
  public half is on the server.
- `DEPLOY_KNOWN_HOSTS`: the server's host key, from `ssh-keyscan your.server` (check its fingerprint
  against the server's). BlamixFiles never accepts an unknown host key by itself.

```yaml
name: deploy
on:
  push:
    branches: [main]

jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with: { python-version: "3.12" }
      - run: pip install git+https://github.com/blamixology/blamixfiles@v1.3.0
      # build your site here
      - name: Put the key and the host key in place
        env:
          DEPLOY_KEY: ${{ secrets.DEPLOY_KEY }}
          DEPLOY_KNOWN_HOSTS: ${{ secrets.DEPLOY_KNOWN_HOSTS }}
        run: |
          mkdir -p ~/.ssh "$RUNNER_TEMP/blamixfiles"
          (umask 077; printf '%s\n' "$DEPLOY_KEY" > ~/.ssh/id_ed25519)
          printf '%s\n' "$DEPLOY_KNOWN_HOSTS" > "$RUNNER_TEMP/blamixfiles/known_hosts"
      - run: blamixfiles sync -f deploy.yaml --site sftp://deploy@your.server --yes
        env:
          BLAMIXFILES_HOME: ${{ runner.temp }}/blamixfiles
```

`--yes` allows the deletes of a mirroring sync; leave it out if the job must never delete.

If you would rather carry a vault to CI than a key, put `vault.bfv` in the `BLAMIXFILES_HOME` folder,
set `BLAMIXFILES_VAULT_PASSWORD` from a secret, and leave `--site` out. The vault then holds only what
you saved in it, so make one just for this job.
