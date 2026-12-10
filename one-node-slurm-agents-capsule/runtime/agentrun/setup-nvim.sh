#!/usr/bin/env bash
# Install the parent-side editor and search tools without root privileges.
set -euo pipefail

if [ "$(uname -s)-$(uname -m)" != Linux-x86_64 ]; then
    printf 'The editor installer requires Linux x86_64.\n' >&2
    exit 1
fi
for tool in curl git tar gzip; do
    command -v "$tool" >/dev/null || { printf 'Missing required tool: %s\n' "$tool" >&2; exit 1; }
done

editor_root="$HOME/.agentrun/nvim"
mkdir -p "$editor_root/bin"
setup_tmp="$(mktemp -d "$editor_root/setup.XXXXXX")"
trap 'rm -rf -- "$setup_tmp"' EXIT

if [ ! -x "$editor_root/bin/nvim" ]; then
    if [ ! -x "$editor_root/nvim-linux-x86_64/bin/nvim" ]; then
        curl -fLSs --retry 3 -o "$setup_tmp/nvim.tar.gz" \
            https://github.com/neovim/neovim/releases/download/v0.11.5/nvim-linux-x86_64.tar.gz
        tar xzf "$setup_tmp/nvim.tar.gz" -C "$setup_tmp"
        "$setup_tmp/nvim-linux-x86_64/bin/nvim" --version
        mv "$setup_tmp/nvim-linux-x86_64" "$editor_root/"
    fi
    ln -sfn ../nvim-linux-x86_64/bin/nvim "$editor_root/bin/nvim"
fi
if ! command -v rg >/dev/null && [ ! -x "$editor_root/bin/rg" ]; then
    curl -fLSs --retry 3 -o "$setup_tmp/rg.tar.gz" \
        https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz
    tar xzf "$setup_tmp/rg.tar.gz" -C "$setup_tmp"
    install "$setup_tmp/ripgrep-14.1.1-x86_64-unknown-linux-musl/rg" "$editor_root/bin/rg"
fi
if ! command -v fd >/dev/null && [ ! -x "$editor_root/bin/fd" ]; then
    curl -fLSs --retry 3 -o "$setup_tmp/fd.tar.gz" \
        https://github.com/sharkdp/fd/releases/download/v10.2.0/fd-v10.2.0-x86_64-unknown-linux-musl.tar.gz
    tar xzf "$setup_tmp/fd.tar.gz" -C "$setup_tmp"
    install "$setup_tmp/fd-v10.2.0-x86_64-unknown-linux-musl/fd" "$editor_root/bin/fd"
fi
if ! command -v tree-sitter >/dev/null && [ ! -x "$editor_root/bin/tree-sitter" ]; then
    curl -fLSs --retry 3 -o "$setup_tmp/tree-sitter.gz" \
        https://github.com/tree-sitter/tree-sitter/releases/download/v0.25.10/tree-sitter-linux-x64.gz
    gzip -d "$setup_tmp/tree-sitter.gz"
    install "$setup_tmp/tree-sitter" "$editor_root/bin/tree-sitter"
fi

editor_config="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/nvim/init.lua"
export NVIM_APPNAME=agentrun-nvim
export PATH="$editor_root/bin:$PATH"
nvim --headless -u "$editor_config" '+Lazy! restore' \
    '+lua if vim.v.errmsg ~= "" then vim.api.nvim_err_writeln(vim.v.errmsg); vim.cmd("cquit") end' +qa
printf 'Editor ready. Run agentrun quick-start to open its tmux tab.\n'
