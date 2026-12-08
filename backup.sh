#!/bin/bash
# Start the terminal cloner inside tmux so closing SSH does not stop it.
cd "$(dirname "$0")"
session=backup
if [ -n "${TMUX:-}" ]; then
  exec .venv/bin/python main.py "$@"
fi
if tmux has-session -t "$session" 2>/dev/null; then
  echo "A copy is already running in tmux session '$session'."
  echo "Attach with: tmux attach -t $session"
  exit 1
fi
tmux new-session -d -s "$session" -c "$PWD" -- .venv/bin/python main.py "$@"
echo "Copy is running in tmux session '$session'. Closing SSH will not stop it."
echo "Attach with: tmux attach -t $session"
