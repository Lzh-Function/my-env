## Long-running processes (procwatch)

- Never leave a process running behind a tool call (`nohup`, `&`, `setsid`, `tmux`/`screen`, background tool options); such launches are refused.
- Known to be long (training, long evaluation, servers): `procwatch start NAME -- COMMAND`. Not sure (tests, builds): `procwatch run -- COMMAND`; past 100 s it keeps running and is handed to procwatch (exit 124). Wrap pipes or `&&` in `bash -c '...'`.
- Check with `procwatch list` / `status NAME` / `tail NAME`; wait with `procwatch wait NAME --timeout 540` and repeat while it returns 124.
- Judge the result only by the exit code procwatch recorded. In an interactive session, start the process, tell the user its name, and check it when notified or asked. Show the receipt with the recorded exit code or signal in the ordinary conversation. Orchestrator parents can use `agent-delegate process NAME` while a writer runs.
