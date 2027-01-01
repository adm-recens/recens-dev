/**
 * harness-approval.js — recens-dev devbox approval guard.
 *
 * Works with the managed opencode permission rules:
 *  - edit/write/apply_patch ask the host user per path/session (permission config).
 *  - bash uses an allowlist for single read-only commands; everything else asks.
 *  - this plugin prevents an allowlisted command from being bypassed with shell
 *    operators or paths outside /projects, strips provider keys from shell
 *    commands, and rejects edit/write targets outside the projects root.
 */

import path from "node:path";

const PROVIDER_KEYS = ["OPENROUTER_API_KEY", "MOONSHOT_API_KEY", "GEMINI_API_KEY"];

const SAFE_COMMANDS = new Set([
  "git", "ls", "pwd", "rg", "grep", "cat", "head", "tail", "wc",
  "stat", "file", "realpath", "readlink", "dirname", "basename",
  "which", "whereis", "type", "id", "whoami", "uname", "date",
  "echo", "printf", "tr", "cut", "od", "hexdump",
  "column", "nl", "sha256sum", "sha1sum", "md5sum", "diff", "cmp", "comm",
]);

const SAFE_GIT_SUBCOMMANDS = new Set([
  "status", "diff", "log", "show",
  "rev-parse", "rev-list", "describe", "shortlog", "blame", "grep",
  "ls-files", "ls-tree", "stash",
]);

const SHELL_META = /[<>|;&$`(){}]|\n/;
const UNSAFE_FLAGS = /^(--pre($|=)|--pre-glob($|=)|--compress-program($|=)|--output($|=)|-o$|--open-files-in-pager($|=)|-O$|--ext-diff|--textconv)/;

function isInsideProjects(target, directory, hostRoot) {
  const roots = ["/projects"];
  if (hostRoot) roots.push(path.resolve(hostRoot));
  for (const root of roots) {
    const resolvedRoot = path.resolve(root);
    if (target === resolvedRoot || target.startsWith(resolvedRoot + "/")) return true;
  }
  const resolvedDir = path.resolve(directory || "/projects");
  if (target === resolvedDir || target.startsWith(resolvedDir + "/")) return true;
  return false;
}

function commandLooksSafe(command) {
  const trimmed = command.trim();
  if (!trimmed) return { ok: false, reason: "empty command" };
  const first = trimmed.split(/\s+/)[0];
  if (!SAFE_COMMANDS.has(first)) return { ok: true };
  const tokens = trimmed.split(/\s+/);
  if (first === "git") {
    const head = trimmed.split(/[;&|<>`()\n]/)[0].trim();
    const headTokens = head.split(/\s+/);
    const sub = headTokens.slice(1).find((t) => !t.startsWith("-"));
    if (!sub || !SAFE_GIT_SUBCOMMANDS.has(sub)) {
      // Not in the read-only git allowlist: the permission layer asks the host.
      return { ok: true };
    }
    if (sub === "stash" && headTokens[2] !== "list" && headTokens[2] !== "show") {
      return { ok: true };
    }
  }
  if (SHELL_META.test(trimmed)) {
    return { ok: false, reason: "shell operators are not allowed with an allowlisted command" };
  }
  for (const token of tokens.slice(1)) {
    if (UNSAFE_FLAGS.test(token)) {
      return { ok: false, reason: `flag ${token} is not allowed with an allowlisted command` };
    }
    if (token.includes("..")) {
      return { ok: false, reason: "parent-directory paths are not allowed with an allowlisted command" };
    }
    if (token.startsWith("/") || token.startsWith("~")) {
      const expanded = token.startsWith("~") ? token.replace(/^~/, process.env.HOME || "/home/devbox") : token;
      const resolved = path.resolve(expanded);
      const hostRoot = process.env.RECENS_PROJECTS_ROOT || "";
      if (!isInsideProjects(resolved, "/projects", hostRoot)) {
        return { ok: false, reason: "paths outside /projects are not allowed with an allowlisted command" };
      }
    }
  }
  return { ok: true };
}

export default async ({ directory }) => {
  const hostRoot = process.env.RECENS_PROJECTS_ROOT || "";
  return {
    "shell.env": async (_input, output) => {
      if (!output || typeof output !== "object") return;
      if (!output.env || typeof output.env !== "object") output.env = {};
      for (const name of PROVIDER_KEYS) output.env[name] = "";
    },

    "tool.execute.before": async (input, output) => {
      const tool = String(input?.tool || "").toLowerCase();
      if (!output || typeof output !== "object") return;
      const args = output.args;
      if (!args || typeof args !== "object") return;

      if (tool === "bash" || tool === "shell") {
        const command = String(args.command || args.cmd || "");
        const verdict = commandLooksSafe(command);
        if (!verdict.ok) {
          throw new Error(`harness: ${verdict.reason}`);
        }
        return;
      }

      if (tool === "edit" || tool === "write" || tool === "apply_patch" || tool === "patch") {
        const filePath = args.filePath || args.filepath;
        if (!filePath) return;
        const resolved = path.resolve(directory || "/projects", String(filePath));
        if (!isInsideProjects(resolved, directory || "/projects", hostRoot)) {
          throw new Error(`harness: write must target a path under /projects (got ${resolved})`);
        }
      }
    },
  };
};
