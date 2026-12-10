# Android Acceptance Commands

These commands are for a later real-device test. They are not executed in this
task. They must not overwrite existing files or use production endpoints or
credentials.

## Preflight

```sh
pkg install python curl runit termux-api
command -v sv runsvdir python curl
ls -l "$HOME/.platrixa/worker.key"
stat -c '%a' "$HOME/.platrixa/worker.key"
```

C-3 publishes locks with a hard link, so confirm the storage supports it before
relying on the lock protocol (it must fail closed, not fall back, if it does not):

```sh
printf x > "$HOME/.platrixa/.lock-probe" \
  && ln "$HOME/.platrixa/.lock-probe" "$HOME/.platrixa/.lock-probe.2" \
  && echo "hard links: OK" \
  && rm -f "$HOME/.platrixa/.lock-probe" "$HOME/.platrixa/.lock-probe.2"
```

Do not set `PLATRIXA_SERVICE_DIR` or `PLATRIXA_ALLOW_SERVICE_DIR_OVERRIDE` in a
production service file. The service directory is derived from the script's own
location; the override switch exists only for the desktop test harnesses.

## Create four service directories (additive only)

```sh
for name in alice bob carol dave; do
  svc="$PREFIX/var/service/platrixa-worker-$name"
  mkdir -p "$svc"
  printf '%s\n' "$name" > "$svc/instance.id"
  chmod 600 "$svc/instance.id"
done
```

## Create four env and key files (synthetic test credentials only)

```sh
for name in alice bob carol dave; do
  env="$HOME/.platrixa/worker-$name.env"
  key="$HOME/.platrixa/worker-$name.key"
  test -e "$env" || cp device/termux/worker.env.example "$env"
  test -e "$key" || printf '%s' "REPLACE_WITH_TEST_TENANT_KEY" > "$key"
  chmod 600 "$env" "$key"
done
```

Edit each env file so that `PLATRIXA_WORKER_ID` is unique and the model URL is
`http://127.0.0.1:11434`.

## Install additive service scripts

Copy the additive `run` and `finish` scripts from this directory into each service
directory without overwriting any unrelated file. Ensure the identity resolver is
available at a path configured by `PLATRIXA_IDENTITY_LIB`.

## Verification

```sh
for name in alice bob carol dave; do
  svc="$PREFIX/var/service/platrixa-worker-$name"
  PLATRIXA_SERVICE_DIR="$svc" \
  PLATRIXA_WORKER_PRINT_COMMAND=1 \
  sh "$svc/run"
done
```

Confirm distinct worker IDs, env files, key files, status files, log files, and
lock files. Confirm all use the same slot directory and `--slot-max 1`.

## Restart test

```sh
for name in alice bob carol dave; do
  sv restart "platrixa-worker-$name"
done
sv status platrixa-worker-alice
sv status platrixa-worker-bob
sv status platrixa-worker-carol
sv status platrixa-worker-dave
```

## Cleanup

```sh
for name in alice bob carol dave; do
  sv down "platrixa-worker-$name"
done
```

## Evidence collection

Collect `sv status` output, per-instance logs, and derived path listings. Do not
collect or print credential values.
