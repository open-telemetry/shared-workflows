"use strict";

const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const os = require("node:os");
const path = require("node:path");

const SOL = "gpt-6.1-sol";
const OPUS = "claude-opus-5.5";
const EFFORT = { [SOL]: "max", [OPUS]: "high" };
const AGREEMENT = "No changes suggested";
const ASSESS = "We\u2019re applying this rule in part to evaluate the rule itself. Is this a good change overall? What, if anything, would you change?";
const APPLY = "Apply your suggestions to the code and the instructions. If you didn\u2019t suggest changes, leave the diff unchanged.";
const PATCH_LIMIT = 2 * 1024 * 1024;
const MAX_ROUNDS = 3;

function reviewPrompt(model) {
  const name = model === SOL ? "Sol" : "Opus";
  return `${name}, what do you think? If you have no changes to suggest, end with \`${AGREEMENT}\` on its own line.`;
}

function responseText(model, data, failed) {
  if (failed || !data?.content?.trim() || data.toolRequests?.length) {
    throw new Error(`The ${model} review turn did not complete`);
  }
  if (Buffer.byteLength(data.content) > 32_000) throw new Error(`The ${model} review response is too large`);
  return data.content;
}

async function review({ context, send, stage, onFirstOpus }) {
  let candidate = stage();
  const originalTree = candidate.tree;
  const turns = [];
  const approvals = new Set();

  async function turn(round, model, phase, prompt) {
    const response = await send(model, prompt);
    const staged = stage();
    if (staged.tree !== candidate.tree) approvals.clear();
    candidate = staged;
    const accepted = phase === "review" && response.split(/\r?\n/).findLast(line => line.trim()) === AGREEMENT;
    if (phase === "review") {
      if (accepted) approvals.add(model);
      else approvals.delete(model);
    }
    turns.push({ round, model, phase, tree: candidate.tree, accepted, response });
    return accepted;
  }

  for (let round = 1; round <= MAX_ROUNDS; round++) {
    for (const model of [SOL, OPUS]) {
      const initial = round === 1 && model === SOL;
      if (round === 1 && model === OPUS) onFirstOpus?.(candidate);
      const accepted = await turn(round, model, initial ? "assessment" : "review",
        initial ? `${context}\n\n${ASSESS}` : reviewPrompt(model));
      if (approvals.size === 2) return { ...candidate, originalTree, decision: "agreement", turns };
      if (!accepted) await turn(round, model, "apply", APPLY);
    }
  }
  return { ...candidate, originalTree, decision: "opus", turns };
}

function git(workspace, args, input) {
  return execFileSync("git", ["-c", "core.hooksPath=/dev/null", ...args], {
    cwd: workspace,
    input,
    maxBuffer: PATCH_LIMIT + 1,
  });
}

function stagedCandidate(workspace, snapshot) {
  const command = (...args) => git(workspace, args);
  if (command("rev-parse", "HEAD").toString().trim() !== snapshot) {
    throw new Error("Review checkout is no longer at the audited commit");
  }
  command("add", "-A", "--", ".", ":(exclude,top).instruction-audit-review.cjs");
  const entries = command("diff-index", "--cached", "--raw", "--no-renames", "-z", snapshot).toString().split("\0");
  for (let i = 0; i < entries.length - 1; i += 2) {
    if (!/^:(?:000000|100644|100755) (?:000000|100644|100755) /.test(entries[i])) {
      throw new Error("The review patch must change regular files");
    }
  }
  const diff = command("diff-index", "--cached", "-p", "--text", "--no-renames", "--no-color", "--no-ext-diff",
    "--no-textconv", snapshot);
  if (diff.length > PATCH_LIMIT || diff.includes(0)) throw new Error("The review patch must be bounded UTF-8 text");
  const patch = new TextDecoder("utf-8", { fatal: true }).decode(diff);
  return { tree: command("write-tree").toString().trim(), patch };
}

async function freshOpus({ workspace, snapshot, candidate, context, withSession }) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "instruction-audit-opus-"));
  git(workspace, ["worktree", "add", "--detach", "--", directory, snapshot]);
  try {
    if (candidate.patch) git(directory, ["apply", "--index"], candidate.patch);
    if (stagedCandidate(directory, snapshot).tree !== candidate.tree) {
      throw new Error("The control did not reproduce the first Opus review tree");
    }
    return await withSession(directory, OPUS, async (session, send) => ({
      status: "completed", session, tree: candidate.tree, model: OPUS,
      response: await send(OPUS, `${context}\n\n${reviewPrompt(OPUS)}`, 300_000),
    }));
  } finally {
    git(workspace, ["worktree", "remove", "--force", "--", directory]);
  }
}

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is required`);
  return value;
}

async function main() {
  const actionsDir = path.join(required("RUNNER_TEMP"), "gh-aw", "actions");
  const sdk = createRequire(path.join(actionsDir, "copilot_sdk_driver.cjs"))("@github/copilot-sdk");
  const { getCopilotMessageRefusal, copilotSessionContext } = require(path.join(actionsDir, "copilot_session.cjs"));
  const { qualifyModelForMultiProvider, parseMultiProviderJson } =
    require(path.join(actionsDir, "copilot_sdk_multi_provider.cjs"));
  const { getEnvPositiveIntOrDefault, parseMaxToolDenialsLimit, buildCopilotSDKPermissionHandler } =
    require(path.join(actionsDir, "copilot_sdk_permissions.cjs"));
  const { parseCopilotSDKToolConfig, buildCopilotSDKSessionToolConfig } =
    require(path.join(actionsDir, "copilot_sdk_tool_config.cjs"));
  const { hasTerminalSafeOutput, runSafeOutputsCLI } = require(path.join(actionsDir, "safeoutputs_cli.cjs"));

  const tmp = "/tmp/gh-aw";
  const task = JSON.parse(fs.readFileSync(path.join(tmp, "agent", "task.txt"), "utf8"));
  const workflowPrompt = fs.readFileSync(path.join(path.dirname(required("GH_AW_PROMPT")), "user.txt"), "utf8");
  const context = `PR: ${task.title}\n\n${task.explanation}\n\n` +
    `Selected rule (${task.path}:${task.line}):\n\n${task.rule}`;
  const workspace = required("GITHUB_WORKSPACE");
  const config = parseMultiProviderJson(process.env.GH_AW_COPILOT_SDK_MULTI_PROVIDER_JSON);
  const qualify = id => config ? qualifyModelForMultiProvider(id, config) : id;
  const models = { [SOL]: qualify(SOL), [OPUS]: qualify(OPUS) };
  if (!models[SOL] || !models[OPUS] || qualify(required("COPILOT_MODEL")) !== models[SOL]) {
    throw new Error("The review requires both configured Copilot models");
  }

  const toolConfig = parseCopilotSDKToolConfig(required("GH_AW_COPILOT_SDK_TOOL_CONFIG"));
  const permissions = { allowedTools: toolConfig.permissions.allowedTools.filter(tool => tool !== "safeoutputs") };
  if (!permissions.allowedTools.length) throw new Error("Missing review tool permissions");
  const reviewTools = buildCopilotSDKSessionToolConfig({
    ...toolConfig, capabilities: { ...toolConfig.capabilities, mcp: false },
  }, sdk);
  const maxDenials = parseMaxToolDenialsLimit(process.env.GH_AW_MAX_TOOL_DENIALS);
  const timeout = getEnvPositiveIntOrDefault("COPILOT_SDK_SEND_TIMEOUT_MS", 600_000);
  const levels = ["none", "error", "warning", "info", "debug", "all"];
  const logLevel = levels.includes(process.env.COPILOT_SDK_LOG_LEVEL) ? process.env.COPILOT_SDK_LOG_LEVEL : "warning";
  const client = new sdk.CopilotClient({
    connection: sdk.RuntimeConnection.forUri(required("COPILOT_SDK_URI"), {
      connectionToken: required("COPILOT_CONNECTION_TOKEN"),
    }),
    workingDirectory: workspace,
    logLevel,
  });

  async function withSession(directory, firstModel, run) {
    let denials = 0;
    let rejectTurn;
    const session = await client.createSession({
      model: models[firstModel],
      reasoningEffort: EFFORT[firstModel],
      ...(config ? { providers: config.providers, models: config.models } : {}),
      workingDirectory: directory,
      systemMessage: { mode: "append", content: workflowPrompt },
      skipCustomInstructions: true,
      enableConfigDiscovery: false,
      mcpServers: {},
      onPermissionRequest: buildCopilotSDKPermissionHandler(permissions, sdk.approveAll, {
        workspaceRoot: directory,
        onDenied: () => {
          if (++denials >= maxDenials) rejectTurn?.(new Error("The review exceeded the tool-denial limit"));
        },
      }),
      ...reviewTools,
    });

    let activeModel = firstModel;
    let observed;
    let failed;
    session.on(event => {
      if (!observed) return;
      const context = copilotSessionContext(event);
      if (context.agentId !== undefined || context.parentToolUseId ||
          (context.sessionId !== undefined && context.sessionId !== session.sessionId)) return;
      if (event.type === "session.error" || (event.type === "session.idle" && event.data.aborted) ||
          (event.type === "assistant.usage" && ["length", "content_filter", "refusal"].includes(event.data.finishReason))) {
        failed = true;
      }
      if (event.type === "assistant.message" || event.type === "assistant.usage") {
        if (typeof event.data?.model === "string" && event.data.model) observed.add(event.data.model);
      }
    });

    async function send(model, prompt, turnTimeout = timeout) {
      if (model !== activeModel) {
        await session.setModel(models[model], { reasoningEffort: EFFORT[model] });
        activeModel = model;
      }
      observed = new Set();
      failed = false;
      const guard = new Promise((_, reject) => { rejectTurn = reject; });
      let message;
      try {
        message = await Promise.race([session.sendAndWait({ prompt }, turnTimeout), guard]);
      } finally {
        rejectTurn = undefined;
      }
      const data = message?.data;
      const text = responseText(model, data, failed || getCopilotMessageRefusal(data));
      if (data.model) observed.add(data.model);
      if (!observed.size || [...observed].some(actual => qualify(actual) !== models[model])) {
        throw new Error(`Could not verify inference on ${model}`);
      }
      observed = undefined;
      console.log(`Completed instruction audit turn on ${model} in session ${session.sessionId}`);
      return text;
    }

    try {
      return await run(session.sessionId, send);
    } finally {
      await session.disconnect();
    }
  }

  let result;
  try {
    await client.start();
    let firstOpus;
    result = await withSession(workspace, SOL, async (session, send) => ({
      ...await review({
        context, send, stage: () => stagedCandidate(workspace, task.snapshot),
        onFirstOpus: candidate => { firstOpus = candidate; },
      }),
      session,
    }));
    if (task.opusControl === true) {
      try {
        result.control = await freshOpus({ workspace, snapshot: task.snapshot, candidate: firstOpus, context, withSession });
      } catch (error) {
        console.error(`Fresh Opus control failed: ${error.message.split(/\r?\n/)[0]}`);
        result.control = { status: "failed" };
      }
    }
  } finally {
    await client.stop();
  }

  if (hasTerminalSafeOutput(required("GH_AW_SAFE_OUTPUTS"), { includeReportIncomplete: true })) {
    throw new Error("A review turn signaled completion before the driver selected a result");
  }
  const payload = JSON.stringify(result);
  if (Buffer.byteLength(payload) > 4 * 1024 * 1024) throw new Error("Review result exceeds the worker limit");
  if (result.patch) {
    // GH-AW forwards aw-*.patch to its detection job.
    fs.writeFileSync(path.join(tmp, "aw-instruction-audit-review.patch"), result.patch, { flag: "wx" });
  }
  fs.writeFileSync(path.join(tmp, "agent", "result.json"), payload, { flag: "wx" });
  runSafeOutputsCLI("noop", { message: "Review complete. The caller validates and handles the selected patch." });
}

if (require.main === module) {
  main().catch(error => {
    console.error(`Instruction audit review failed: ${error.message.split(/\r?\n/)[0]}`);
    process.exitCode = 1;
  });
}

module.exports = { review, responseText };
