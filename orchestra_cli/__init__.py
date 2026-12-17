"""orchestra — the OrchestraOS install/doctor/supervisor CLI (stdlib only).

    orchestra init     create the data dir, orchestra.toml, venv, npm installs, builds
    orchestra doctor   check CLIs/auth, ports, tmux, config keys, builds, rotation beat
    orchestra up       run gateway + api + dashboard + arturo + the beats under one supervisor
    orchestra down     stop a running supervisor
    orchestra status   show what the supervisor is running
    orchestra tailscale-users  who the web terminal and voice call let in (--seed: this machine's own login, if absent)
    orchestra install-unit  install systemd units so the stack (and its seats) come back after a reboot
    orchestra starter  the default first-install team: gm (T0) -> a project manager (T1) -> a worker (T2)
    orchestra spawn    register + launch a seat in tmux (--gm = the General Manager)
    orchestra rotate   rotate a seat: successor answers the baton's canary, strict grade, promote
    orchestra memory   the conversation index: `memory search "<words>"`, `memory ingest <agent> --session <id>`
    orchestra gateway  gateway providers (API-key endpoints, daily free quota): `gateway list`, `gateway check`
    orchestra react    an agent reacts to a message in its own chat: `react 👍`, `react 🎉 --to <ref>`, `react --remove`

Everything comes from orchestra.toml (path: $ORCHESTRA_CONFIG, else <repo>/orchestra.toml)
plus a few env vars; there are no operator-specific literals in this package.
"""
