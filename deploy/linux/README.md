# Linux laptop setup

Taskwarrior syncs itself; Timewarrior is mirrored through the `timewarrior/`
prefix of the same bucket, pulled when a task is started or stopped and pushed
after writes, so machines used one at a time share one time log.

1. Taskwarrior 3.6+ (release binary or `cargo install taskwarrior`; distro
   packages are usually older) and Timewarrior 1.4+ (`apt install timewarrior`).
2. `~/.taskrc` from the Mac (drop the theme include), `~/.config/task/sync.rc`
   (mode 600) with the bucket, region, the machine's own bucket-only IAM key and
   the encryption secret, and `recurrence=0`.
3. `aws` CLI on PATH (adjust `AWS_BIN` in the hooks if it is not `/usr/bin/aws`).
4. Clone this repo at `~/projects/taskwarrior-mcp`, or edit the paths in the
   hooks and the service file.
5. Hooks: copy `on-launch.sync`, `on-exit.sync-background`,
   `on-modify.timew-pull` and Taskwarrior's stock `on-modify.timewarrior` into
   `~/.task/hooks/`, executable. Hooks run in name order, so the pull runs
   right before the Timewarrior hook.
6. First run: `task sync`, then `deploy/linux/timew-s3-sync.sh pull`.
7. Before editing with `timew` directly on a machine you have not just used,
   run `deploy/linux/timew-s3-sync.sh pull`. Optional, to push such edits: copy `timew-s3-sync.path` and
   `timew-s3-sync.service` to `~/.config/systemd/user/`, then
   `systemctl --user daemon-reload && systemctl --user enable --now timew-s3-sync.path`.

Never track time on two machines at the same moment: Timewarrior cannot merge
overlapping edits, and the last machine to push wins.
