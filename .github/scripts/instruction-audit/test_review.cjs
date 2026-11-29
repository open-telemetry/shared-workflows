"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { review, responseText } = require("./review.cjs");

const SOL = "gpt-6.1-sol";
const OPUS = "claude-opus-5.5";
const AGREE = "No changes suggested";
const APPLY = "Apply your suggestions to the code and the instructions. If you didn\u2019t suggest changes, leave the diff unchanged.";

function fixture(steps) {
  let candidate = { tree: "original", patch: "original patch" };
  let index = 0;
  const prompts = [];
  return {
    prompts,
    run: () => review({
      context: "PR context",
      stage: () => candidate,
      send: async (model, prompt) => {
        prompts.push(prompt);
        const [expectedModel, expectedTree, reply, edit] = steps[index++];
        assert.equal(model, expectedModel);
        assert.equal(candidate.tree, expectedTree);
        if (reply instanceof Error) throw reply;
        if (edit) candidate = { tree: edit, patch: edit === "base" ? "" : `${edit} patch` };
        return reply;
      },
    }),
  };
}

test("Opus still reviews after Sol applies a suggestion that clears the patch", async () => {
  const f = fixture([
    [SOL, "original", "Drop the fix."],
    [SOL, "original", "Removed the fix.", "base"],
    [OPUS, "base", `Leave it empty.\r\n${AGREE}\r\n\r\n`],
    [SOL, "base", AGREE],
  ]);
  const result = await f.run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.patch, "");
  assert.deepEqual(f.prompts, [
    "PR context\n\nWe\u2019re applying this rule in part to evaluate the rule itself. Is this a good change overall? What, if anything, would you change?",
    APPLY,
    `Opus, what do you think? If you have no changes to suggest, end with \`${AGREE}\` on its own line.`,
    `Sol, what do you think? If you have no changes to suggest, end with \`${AGREE}\` on its own line.`,
  ]);
});

test("approval is exact and applies only to the same staged diff", async () => {
  const f = fixture([
    [SOL, "original", "Keep the fix."],
    [SOL, "original", "Left it unchanged."],
    [OPUS, "original", `${AGREE}.`],
    [OPUS, "original", AGREE],
    [SOL, "original", AGREE],
    [OPUS, "original", "Edit the rule."],
    [OPUS, "original", "Edited the rule.", "revised"],
    [SOL, "revised", AGREE],
    [OPUS, "revised", AGREE],
  ]);
  const result = await f.run();
  assert.equal(result.decision, "agreement");
  assert.equal(result.tree, "revised");
  assert.equal(f.prompts[3], APPLY);
  assert.deepEqual(result.turns.filter(t => t.accepted).map(t => [t.model, t.tree]), [
    [SOL, "original"], [SOL, "revised"], [OPUS, "revised"],
  ]);
});

test("after three rounds the last Opus apply determines the patch", async () => {
  const steps = [];
  for (let round = 1; round <= 3; round++) {
    const previous = round === 1 ? "original" : `opus-${round - 1}`;
    steps.push(
      [SOL, previous, "Change this."],
      [SOL, previous, "Applied.", `sol-${round}`],
      [OPUS, `sol-${round}`, "Change it again."],
      [OPUS, `sol-${round}`, "Applied.", `opus-${round}`],
    );
  }
  const result = await fixture(steps).run();
  assert.equal(result.turns.length, 12);
  assert.equal(result.decision, "opus");
  assert.equal(result.patch, "opus-3 patch");
});

test("an incomplete Opus turn cannot select an earlier candidate", async () => {
  const f = fixture([
    [SOL, "original", "Keep the fix."],
    [SOL, "original", "Left it unchanged."],
    [OPUS, "original", new Error("session closed")],
  ]);
  await assert.rejects(f.run(), /session closed/);
  assert.equal(f.prompts.length, 3);
});

test("the API treatment flag does not make a completed response a refusal", () => {
  const message = { content: AGREE, rte: true };
  assert.equal(responseText(SOL, message, false), AGREE);
  assert.throws(() => responseText(SOL, message, true), /did not complete/);
  assert.throws(() => responseText(SOL, { ...message, toolRequests: [{}] }, false), /did not complete/);
});
