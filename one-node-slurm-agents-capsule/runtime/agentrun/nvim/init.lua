-- LazyVim core from wsl-wezterm-zellij, with parent-side storage.
vim.g.mapleader = " "
vim.g.maplocalleader = "\\"
vim.opt.termguicolors = true
vim.keymap.set({ "n", "i", "v" }, "<C-z>", "<Nop>")
-- Page scrolling through Neovim's leader keys.
vim.keymap.set({ "n", "x" }, "<leader>k", "<C-b>", { desc = "Scroll Page Up" })
vim.keymap.set({ "n", "x" }, "<leader>j", "<C-f>", { desc = "Scroll Page Down" })

local config = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":h")
local data = vim.fn.stdpath("data")
-- Keep plugin updates and the lock file in the user's data directory.
local lockfile = data .. "/lazy-lock.json"
if not vim.uv.fs_stat(lockfile) then
  vim.fn.mkdir(data, "p")
  vim.fn.writefile(vim.fn.readfile(config .. "/lazy-lock.json"), lockfile)
end
local lock = vim.json.decode(table.concat(vim.fn.readfile(lockfile), "\n"))
local function bootstrap(name, repo)
  local path = data .. "/lazy/" .. name
  if not vim.uv.fs_stat(path) then
    local output = vim.fn.system({ "git", "clone", "--filter=blob:none", repo, path })
    if vim.v.shell_error ~= 0 then
      error("Failed to clone " .. name .. ": " .. output)
    end
    output = vim.fn.system({ "git", "-C", path, "checkout", lock[name].commit })
    if vim.v.shell_error ~= 0 then
      error("Failed to check out " .. name .. ": " .. output)
    end
  end
  return path
end
vim.opt.rtp:prepend(bootstrap("lazy.nvim", "https://github.com/folke/lazy.nvim.git"))
-- Load all LazyVim specs before lazy.nvim updates the lock for installed plugins.
bootstrap("LazyVim", "https://github.com/LazyVim/LazyVim.git")
require("lazy").setup({
  lockfile = lockfile,
  defaults = { version = false },
  spec = {
    { "LazyVim/LazyVim", import = "lazyvim.plugins" },
    { import = "lazyvim.plugins.extras.editor.snacks_picker" },
    { import = "lazyvim.plugins.extras.editor.snacks_explorer" },
    {
      "folke/snacks.nvim",
      opts = {
        dashboard = { enabled = false },
        image = { enabled = false },
      },
    },
  },
  checker = { enabled = false },
})
