## Long-running processes (procwatch)

- Never leave a process running behind a tool call (`nohup`, `&`, `setsid`, `tmux`/`screen`, background tool options); such launches are refused.
- Known to be long (training, long evaluation, servers): `procwatch start NAME -- COMMAND`. Not sure (tests, builds): `procwatch run -- COMMAND`; past 100 s it keeps running and is handed to procwatch (exit 124). Wrap pipes or `&&` in `bash -c '...'`.
- In interactive agentrun worker or orchestrator sessions, do independent work or end the turn for a notification. Only if the listener is unavailable or Stop requests it, run `agent-delegate wait-any --timeout 300` alone in the foreground, with a longer tool timeout. It covers all processes, delegations and reviews. No Monitor or heartbeat shell loop. On wait_again check for new input and repeat only if needed.
- Check with `procwatch list` / `status NAME` / `tail NAME`. In batch runs or for a single process, wait with `procwatch wait NAME --timeout 540` and repeat while it returns 124.
- Judge the result only by the exit code procwatch recorded. In an interactive session, start the process, tell the user its name, and check it when notified or asked. Show the receipt with the recorded exit code or signal in the ordinary conversation. Orchestrator parents can use `agent-delegate process NAME` while a writer runs.
