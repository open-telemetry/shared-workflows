"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { review, responseText } = require("./review.cjs");

const ASTRA = "gpt-6.3-astra";
const OPUS = "claude-opus-5.5";
const AGREE = "No changes suggested";

function fixture(astraSteps, opusSteps, originalPatch = "original patch") {
  const prompts = [];
  const actions = [];
  let started = 0;
  let bothStarted;
  const ready = new Promise(resolve => { bothStarted = resolve; });

  function reviewer(model, steps) {
    let tree;
    let index = 0;
    return {
      checkout: value => { tree = value; },
      stage: () => ({ tree, patch: tree === "original" ? originalPatch : tree === "base" ? "" : `${tree} patch` }),
      async send(prompt) {
        prompts.push(prompt);
        assert.ok(index < steps.length, `Unexpected extra turn for ${model}`);
        const [input, response, edited] = steps[index++];
        assert.equal(tree, input);
        if (index === 1) {
          if (++started === 2) bothStarted();
          await ready;
        }
        if (response instanceof Error) throw response;
        tree = edited ?? tree;
        return { model, session: `session-${model}`, response };
      },
    };
  }

  return {
    prompts, actions,
    run: () => review({
      context: "Original rule",
      original: { tree: "original", patch: originalPatch },
      astra: reviewer(ASTRA, astraSteps),
      opus: reviewer(OPUS, opusSteps),
      request: async action => actions.push(action),
    }),
  };
}

test("the first reviewers start in parallel on an identical fix before relaying replies", async () => {
  const initialOpus = `Keep the original.\r\n${AGREE}\r\n\r\n`;
  const f = fixture([["original", AGREE, "base"], ["original", AGREE, "base"]],
    [["original", initialOpus], ["base", AGREE]]);
  const result = await f.run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.patch, "");
  assert.equal(result.astra, undefined);
  assert.equal(f.prompts[0], f.prompts[1]);
  assert.ok(f.prompts[0].startsWith("Original rule\n\n"));
  assert.ok(f.prompts[2].includes(initialOpus));
  assert.equal(Object.hasOwn(result, "drafts"), false);
  assert.deepEqual(result.turns.slice(0, 2).map(({ model, tree }) => ({ model, tree })),
    [{ model: ASTRA, tree: "base" }, { model: OPUS, tree: "original" }]);
  assert.deepEqual(f.actions, ["Start reviewers", "Exchange reviews"]);
});

test("first-round agreement fits a large patch in the review result", async () => {
  const patch = "x".repeat(1.5 * 1024 * 1024);
  const result = await fixture([["original", AGREE]], [["original", AGREE]], patch).run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.turns.length, 2);
  assert.equal(result.patch, patch);
  const payload = JSON.stringify({ ...result, session: "moderator-session" });
  assert.ok(Buffer.byteLength(payload) <= 4 * 1024 * 1024);
});

test("both reviewers must approve the same exact tree", async () => {
  const f = fixture([["original", `${AGREE}.`], ["original", AGREE, "astra-2"], ["opus-2", AGREE]],
    [["original", AGREE], ["astra-2", AGREE, "opus-2"]]);
  const result = await f.run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.tree, "opus-2");
  assert.deepEqual(result.turns.filter(t => t.accepted).map(t => [t.model, t.tree]), [
    [OPUS, "original"], [ASTRA, "astra-2"], [OPUS, "opus-2"], [ASTRA, "opus-2"],
  ]);
});

test("Astra's unchanged approval of an Opus proposal ends round three without another Opus turn", async () => {
  const f = fixture([["original", AGREE], ["original", "Keep my first draft."], ["opus-2", AGREE]],
    [["original", "Keep evaluating."], ["original", "Revise cleanup ownership.", "opus-2"]]);
  const result = await f.run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.tree, "opus-2");
  assert.equal(result.turns.length, 5);
  assert.equal(result.turns[3].accepted, false);
});

test("the last Opus edit requires an explicit tie-break to select its tree", async () => {
  const astra = [["original", "Change this.", "astra-1"], ["opus-1", "Change this.", "astra-2"],
    ["opus-2", "Change this.", "astra-3"]];
  const opus = reply => [["original", "Change it again.", "opus-1"], ["astra-2", "Change it again.", "opus-2"],
    ["astra-3", reply, "opus-3"]];
  const result = await fixture(astra, opus("Final decision: Preserve the existing cleanup.")).run();
  assert.equal(result.turns.length, 6);
  assert.equal(result.decision, "opus");
  assert.equal(result.reason, "Preserve the existing cleanup.");
  assert.equal(result.patch, "opus-3 patch");
  assert.deepEqual(result.astra, { tree: "astra-3", patch: "astra-3 patch" });
  await assert.rejects(fixture(astra, opus(AGREE)).run(), /did not explicitly select/);

  const discard = opus("Final decision: Discard the patch.");
  discard[2][2] = "base";
  const discarded = await fixture(astra, discard).run();
  assert.equal(discarded.patch, "");
  assert.equal(discarded.astra, undefined);

  const acceptsAstra = opus(AGREE);
  acceptsAstra[2] = ["astra-3", AGREE];
  const agreed = await fixture(astra, acceptsAstra).run();
  assert.equal(agreed.decision, "agreement");
  assert.equal(agreed.tree, "astra-3");
  assert.equal(agreed.astra, undefined);
});

test("an incomplete Opus turn cannot select an earlier candidate", async () => {
  const f = fixture([["original", AGREE]], [["original", new Error("session closed")]]);
  await assert.rejects(f.run(), /session closed/);
  assert.deepEqual(f.actions, ["Start reviewers"]);
});

test("the API treatment flag does not make a completed response a refusal", () => {
  const message = { content: AGREE, rte: true };
  assert.equal(responseText(ASTRA, message, false), AGREE);
  assert.throws(() => responseText(ASTRA, message, true), /did not complete/);
  assert.throws(() => responseText(ASTRA, { ...message, toolRequests: [{}] }, false), /did not complete/);
});
