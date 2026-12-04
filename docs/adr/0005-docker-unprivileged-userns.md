# 0005. Docker без привилегий: uid 1000 + seccomp/apparmor/systempaths unconfined

Дата: 2026-12-03. Статус: принято (проверено на Pop!_OS 24.04 + Docker 29; CI — ubuntu-latest).

## Контекст

bubblewrap в контейнере без setuid нуждается в user namespaces. Замеры: default seccomp → «No permissions to create new
namespace»; `seccomp=unconfined` → «Failed to make / slave» (AppArmor); `+apparmor=unconfined` → «Can't mount proc»
(маскированный `/proc`). `--privileged` и `--cap-add ALL` работают, но дают контейнеру лишнее.

## Решение

Контейнер работает как uid 1000 без `--privileged` и без cap-add; только `security_opt: seccomp=unconfined,
apparmor=unconfined, systempaths=unconfined`; контур `cpus: 2`, `mem_limit: 4g`. Условие хоста: unprivileged user
namespaces разрешены (на Ubuntu ≥ 23.10 — `kernel.apparmor_restrict_unprivileged_userns=0` либо unconfined-профиль).
Проверка при развёртывании — `bwrap … print("bwrap-ok")` в `runbooks/production.md`.

## Последствия

- Хост-граница контейнера слабее default-профиля seccomp/AppArmor — принято осознанно: внутри контейнера только
  агент без секретов, кроме `.env`; песок внутри всё равно изолирует модель.
- На хостах с запрещёнными userns bwrap не заработает — тогда вариант Б: агент под systemd на хосте, Docker только для
  чего-то ещё (не реализовано).
