# fastmail-backup

Container image with the tools for a download-only backup of Fastmail mail, contacts and calendars:

- [isync](https://isync.sourceforge.io/) (`mbsync`): IMAP -> Maildir
- [vdirsyncer](https://vdirsyncer.pimutils.org/): CardDAV/CalDAV -> one `.vcf` / `.ics` file per item
- `fastmail-tools`: aggregate export files and mirror verification (Python, stdlib only)

The image only ships the tools. Configuration, secrets, scheduling, restic and alerting live in the
`fastmail-backup` Ansible role in [ansible-unx](https://github.com/r0bj/ansible-unx).

Image: `ghcr.io/r0bj/fastmail-backup:<version>`, `linux/amd64`, Alpine 3.25, runs as `nobody` (uid/gid `65534`).

## Container layout

| Path | Purpose |
|---|---|
| `/config` | `mbsyncrc`, `vdirsyncer.conf` (read-only mount; `VDIRSYNCER_CONFIG=/config/vdirsyncer.conf`) |
| `/run/secrets` | app passwords read via `PassCmd` / `password.fetch` (read-only mount) |
| `/data` | mirror root (`FMB_DATA=/data`) |

```
/data/maildir/                      mbsync Maildir
/data/dav/contacts/<collection>/    one .vcf per contact
/data/dav/calendars/<collection>/   one .ics per event
/data/dav/export/                   all-contacts.vcf, <calendar>.ics
/data/state/counts.json             counts of the previous verify run
```

## Usage

```bash
run() {
  docker run --rm --user 65534:65534 \
    -v /srv/fastmail/config:/config:ro -v /srv/fastmail/secrets:/run/secrets:ro -v /srv/fastmail/data:/data \
    ghcr.io/r0bj/fastmail-backup:0.1 "$@"
}
run sh -c 'yes | vdirsyncer discover && vdirsyncer sync'
run fastmail-tools export --calendar-name Robert --ics-file robert.ics
run mbsync -c /config/mbsyncrc --all
run fastmail-tools verify --drop-threshold 0.10   # metrics on stdout, log on stderr
```

### fastmail-tools

- `export` writes `all-contacts.vcf` (all vCards, CRLF line endings, unchanged content) and `<ics-file>`:
  one `VCALENDAR` with every event (recurrence overrides included) and each `VTIMEZONE` once.
  Malformed items are skipped with a warning.
- `verify` counts messages (`cur/` + `new/`), contacts, contacts with `PHOTO`, and events. It warns when a count
  dropped by more than `--drop-threshold` since the previous run, and exits 2 when a count is 0 (the previous
  state is kept). Prometheus metrics go to stdout:

  ```
  fastmail_backup_items{kind="messages|contacts|contacts_with_photo|events"}
  fastmail_backup_items_previous{kind="..."}
  ```

## Development

```bash
python3 -m unittest discover -s tests -v
docker build -t fastmail-backup:dev .
docker run --rm --user root -v "$PWD:/src:ro" -w /src fastmail-backup:dev python3 -m unittest discover -s tests -v
```

## Release

GitHub Actions builds the image and runs the tests inside it on every push and pull request.
Pushing a tag publishes the image under that tag:

```bash
git tag 0.1 && git push origin 0.1
```

Tags are immutable; Alpine security updates get a new tag (e.g. `0.1` -> `0.2`). The base image is pulled
fresh on every build. Then bump `fastmail_backup_image` in ansible-unx.

After the first release, make the package public in GitHub (Packages -> fastmail-backup -> Package settings ->
Change visibility), so hosts can pull it without credentials.
