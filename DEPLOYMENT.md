# Home server deployment

Pushes to `main` and manual runs of **Build and deploy home server** build an amd64 image on GitHub-hosted infrastructure and publish it to the private GHCR package `ghcr.io/qqq300kuai/filehub`. The repository-scoped `home-filehub` runner, labeled `filehub-home`, deploys the exact image digest after a successful build.

The home server keeps its deployment files in `/data/deploy/filehub/`:

- `compose.yml`: preserves host port 8300 and mounts `/data/code/filehub/data` at `/data`.
- `.env`: server-local application credentials copied from the original deployment; never committed.
- `.image.env`: current image reference, with the previous reference saved in `.previous-image.env`.
- `deploy.sh`: pulls the image, updates the `filehub` Compose project, checks the homepage, and attempts to restore the previous image if startup fails. Application data changes are not rolled back.

GHCR authentication uses each job's temporary `GITHUB_TOKEN`, with its Docker credentials removed when the job exits. No permanent registry secret is required in the repository.

The runner runs as the `github-runner-filehub` systemd user service for `phil`. Lingering is enabled so it starts without an interactive login. Inspect it with `systemctl --user status github-runner-filehub` or `journalctl --user -u github-runner-filehub` on the server.

The root `docker-compose.yml` is unchanged and remains available for local/manual deployments. On the home server, manage the new deployment with:

```bash
cd /data/deploy/filehub
docker compose -p filehub --env-file .image.env -f compose.yml ps
```

Do not run the old and new Compose configurations simultaneously: they use the same service, port, and persistent files.
